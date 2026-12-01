# Harness Hook producer authority matrix

This matrix records real owning boundaries. A lifecycle enum is not evidence that a
producer exists. `/api/v1/health` exposes the same distinction as typed
`HookProducerHealth` records.

| Lifecycle point | Owning boundary | State | Enforcement semantics |
| --- | --- | --- | --- |
| `model.before_route` | `ModelGateway.invoke` | implemented and composed | deny, retry, and unapplied patch stop routing before a route-request event or provider call; approval is rejected at compile/runtime because this owner has no resumable continuation |
| `process.before_spawn` | one-shot LocalDev/Podman execution or native `process.start` | implemented and composed | stops before a declared one-shot backend or managed child is spawned; connector/native service calls emit nothing; the internal `hook_runner` sandbox is excluded to prevent self-recursion |
| `process.after_spawn` | LocalDev/Podman `OneShotProcessBackend` callback or native child creation | implemented and composed | emitted only after `create_subprocess_exec` succeeds; ordinary native/connector service execution and the internal Hook runner emit no process lifecycle |
| `process.on_exit` | one-shot backend callback or native managed-child watcher | implemented and composed | emitted only after the owned OS child has a terminal return code; native `process.start` is observed when its child exits, not when the start tool returns |
| `memory.before_write` | governed async `MemoryStore` facade | implemented and composed | stops create, update, or delete before the SQL authority mutation |
| `memory.after_write` | governed async `MemoryStore` facade | implemented and composed | isolated observer after the mutation/index update completes |
| `memory.after_retrieve` | governed async `MemoryStore` facade | implemented and composed | isolated observer; query content and retrieved content are omitted |
| `artifact.before_promote` | `WorkspaceManager.promote_file_governed` | implemented; caller migration required | stops before reading/installing the promoted file |
| `artifact.after_promote` | `WorkspaceManager.promote_file_governed` | implemented; caller migration required | isolated observer after atomic installation |
| `command.before_validate` | `CommandHookLifecycle` | implemented for Skills, typed Git mutations, and workspace-authorized Hook mutations | atomic outer claim makes validation exact-once; deny/retry/unapplied patch are terminal, while approval durably suspends the fingerprint, same key, exact Hook invocation, and ordered validation-plan identity before later validators and domain work resume |
| `command.after_accept` | `CommandHookLifecycle` | implemented for Skills, typed Git mutations, and workspace-authorized Hook mutations | isolated observer only after the idempotent response is durable; its result or infrastructure failure cannot falsify an accepted command |
| `event.after_append` | post-commit `EventHub.publish` | degraded; implemented for published envelopes | observer-only; EventHub isolates it after commit, while the observer itself is awaited before its durable event claim completes; event ID/hash and stable invocation IDs govern recovery; sync-only append owners are not falsely claimed |
| `approval.requested` | canonical published `approval.requested` event | implemented globally | exactly one structural dispatch for Skill, Tool, Demo, and Graph producers; the former direct Skill dispatch was removed |
| `team.after_compose` | canonical published `team.instance_created` event | implemented globally | every current `create_team_instance` owner publishes this event after the row exists; event-ID dedupe provides one structural dispatch |
| `agent.after_finish` | terminal AgentState transition | unavailable | terminal writes have multiple owners and are not uniformly paired with a canonical event; partial event mapping would overstate coverage |
| `workspace.before_open` / `after_open` / `before_close` | none in `WorkspaceManager` | unavailable | the manager authorizes paths but owns no open/close transition; wire at application/control startup and shutdown, not file reads |
| `git.before_push` / `git.after_push` | typed `GitWorkspaceService.push_remote` command | implemented and composed | the before point gates one authenticated, explicitly confirmed, exact promoted-commit push before the host credential broker; the after point is an isolated observer after the broker result is validated and persisted; completed command replay bypasses both |

The post-commit observer never receives event payload or metadata. It sees bounded
event/aggregate/actor identity and sequence fields only. A durable command claim keyed by
event ID/hash prevents duplicate completion across process restarts. Infrastructure
failure leaves the claim pending for startup recovery. Stable per-event/per-Hook
invocation IDs replay an action only when no invocation was started; a recovered
invocation that crossed the `started` boundary without terminal evidence is not repeated
and degrades producer health as indeterminate. Hook invocation events created inside the
observer inherit recursion depth and are not redispatched. Observer errors and decisions
cannot roll back or hide the canonical event. Application shutdown stops new observer
work and drains or cancels both EventHub and HookService task sets within bounded time.
`GitWorkspaceService` currently appends its transactional events with
`EventJournal.append_sync` inside synchronous units of work and does not republish those
envelopes to the in-process hub after commit. Therefore `event.after_append` health is
deliberately `degraded`: it covers envelopes actually sent through `EventHub.publish`,
not every canonical journal append. General coverage requires a post-commit outbox-to-
Hook relay; dispatching inside the Git transaction would introduce reentrancy/deadlock
risk and would not be an after-commit boundary.

## Application composition

The application binds the singleton `HookService` immediately after its owners are
constructed:

```python
models.bind_hook_dispatcher(hooks)
execution.bind_hook_dispatcher(hooks)
memory.bind_hook_dispatcher(hooks)
workspace.bind_hook_dispatcher(hooks)
```

`SkillPlatform` receives `CommandHookLifecycle(hooks)` in `build_skill_platform`.
Typed Git and workspace-authorized Hook mutation routes construct the same lifecycle
from `app.hooks` and reserve an outer atomic command envelope before dispatch. All three
owners handle `rejected`/`suspended` claims through `validate_claimed_command` /
`resume_suspended_command`. Global/system
Hook HTTP mutations are intentionally unavailable with
`command_hook_authority_unavailable` before claim or mutation: the non-null invocation
and event authority requires a real workspace, and selecting or fabricating one would be
false evidence. A future system-authority command/event stream is the prerequisite.

Command validation uses a deterministic command identity and stable per-Hook invocation
identity. An approval result stores `suspended` authority with its request fingerprint
and approval ID plus a digest of the ordered applicable Hook IDs, pinned versions,
content hashes, statuses, revisions, and positions. Pending retries return the same
approval without rerunning Hooks. One decided retry exclusively transitions
`suspended -> resuming`, resolves the exact Hook invocation, replays already-completed
validators from durable evidence, and runs later ordered validators once. Disable,
version, addition, removal, condition, or ordering drift terminally rejects an approved
claim before domain work; denial and expiry terminalize against the pinned invocation
independently of current registration. Only after an unchanged chain continues does the
command return to `pending` for domain execution. A concurrent retry remains blocked,
and failure after domain execution begins deliberately remains pending and indeterminate
rather than repeating a possible side effect.

Approval is not a generic Hook continuation. Only `command.before_validate` has a
durable producer resumer. The compiler rejects `failure_policy: approval` at every
other lifecycle, and runtime validation converts legacy manifests or handler-returned
`approval_required` decisions there into a durable fail-closed denial without creating
an Approval row. Hook producer health reports this partial approval-continuation
authority as degraded rather than implying that an operator decision can resume a
model, tool, memory, process, agent, or other owner that has already returned.

Command approval evidence contains bounded consent facts only: deterministic
`command_id`, `command_type`, workspace/run/task/agent authority IDs where present,
actor type/id, `approval_scope: once`,
`approval_duration: single_command_execution`, and `request_sha256`. The specific
approval title/summary and the same fields are retained in both Approval details and
the canonical `approval.requested` event. Request content and the raw idempotency key
are never copied into this evidence.

Project Hook execution uses the brokered workspace service identity when no agent/run
authority exists. It retains structural Tool/execution evidence, fixed read-only/no-
network/no-secret attenuation, and skips process lifecycle only for the internal
`hook_runner` adapter to prevent a `process.before_spawn` Hook invoking itself. Context
is structural and bounded by default. Content is passed only when the manifest requires
`hook.context.content` and the server capability provider grants it; arbitrary `*_id`,
string `*_count`/`*_bytes`, and non-boolean `has_*` fields are not treated as structural.

Skill `hook_bindings` are validated for duplicates, enabled state, and workspace
ownership before child/worktree creation, model routing, or Tool work. The immutable
runtime scope annotates matching ordinary lifecycle dispatch; a bound Hook runs once per
matching operation (including every Tool call), without a second binding-specific
dispatch or once-per-Skill suppression.

Agent `workspace.promote` is disabled and omitted from every built-in grant because the shared
workspace is the protected primary Git worktree. Agent changes must use linked-worktree commit
and governed integration/promotion; no artifact Hook can authorize a bypass. The governed
`WorkspaceManager.promote_file_governed(...)` facade remains available for a future typed
operator/integration-owner artifact authority, so artifact-promotion producer health is
deliberately `degraded` until such an owner is composed.

Repository recovery currently has no typed idempotent request body, so it is not labeled
as a command-lifecycle producer. Adding a recovery request contract and idempotency key is
the exact prerequisite; emitting a callback from the current parameterless route would
not be replay-safe.

`agent.after_finish` needs one atomic terminal-transition API that writes both
`AgentState` and its outbox event. Today most runtime paths emit
`agent.instance_completed`, `agent.instance_failed`, or `agent.instance_cancelled`, but
AgentFactory worktree-materialization failure and one demo completion shortcut update
state without that event. Mapping only the event-emitting paths would not be an
exactly-once platform contract.
