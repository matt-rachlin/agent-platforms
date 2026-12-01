# 02 — First-Class Hooks Subsystem Specification

## 1. Definition

A **Harness Hook** is a versioned, policy-controlled handler attached to a stable platform lifecycle point.

Hooks provide deterministic extension seams for validation, transformation, observation, wrapping and bounded actions.

Harness hooks are broader than LangChain middleware. LangChain middleware becomes one adapter behind the platform hook contracts.

## 2. Hook kinds

- **observer** — receives immutable event/context and records telemetry or evidence;
- **validator** — allows, denies or requests approval;
- **transformer** — returns a schema-validated replacement or patch;
- **wrapper** — surrounds an operation and may implement retry/fallback/timing;
- **action** — requests a governed tool/workflow side effect.

Observers cannot mutate authoritative state directly. Actions go through normal command/tool policy.

## 3. Stable lifecycle vocabulary

### Workspace and trust

- `workspace.before_trust`
- `workspace.after_trust`
- `workspace.before_open`
- `workspace.after_open`
- `workspace.before_close`

### Commands and runs

- `command.before_validate`
- `command.after_accept`
- `run.before_start`
- `run.after_finish`
- `run.on_error`
- `run.on_cancel`

### Agents and teams

- `agent.before_instantiate`
- `agent.after_instantiate`
- `agent.before_turn`
- `agent.after_turn`
- `agent.after_finish`
- `team.after_compose`

### Context and memory

- `context.before_build`
- `context.after_build`
- `memory.before_write`
- `memory.after_write`
- `memory.after_retrieve`

### Models

- `model.before_route`
- `model.before_call`
- `model.after_call`
- `model.on_error`

### Tools and processes

- `tool.before_authorize`
- `tool.before_execute`
- `tool.after_execute`
- `tool.on_error`
- `process.before_spawn`
- `process.after_spawn`
- `process.on_exit`

### Artifacts, approvals and Git

- `artifact.before_promote`
- `artifact.after_promote`
- `approval.requested`
- `approval.decided`
- `git.before_commit`
- `git.after_commit`
- `git.before_integrate`
- `git.after_integrate`
- `git.before_push`
- `git.after_push`

### Events

- `event.after_append` — observer-only and recursion-protected.

New lifecycle points require versioned architecture review. Do not allow arbitrary free-form names in production definitions.

## 4. Hook definition

Required fields:

- `hook_id`, name, title and version;
- lifecycle point;
- kind;
- scope: system, user, workspace;
- source/trust class;
- priority and dependency ordering;
- conditions/filter expression;
- execution mode: in-process builtin, service call, sandboxed command/workflow;
- input/output schemas;
- timeout;
- retry policy;
- failure mode: fail closed, fail open, request approval;
- synchronous/asynchronous;
- mutation permissions;
- required capabilities and secrets;
- rate/budget limits;
- enabled status;
- provenance/signature;
- tests and compatibility.

## 5. Ordering

Hook order is deterministic:

1. platform-mandatory hooks;
2. workspace policy hooks;
3. user hooks;
4. plugin hooks.

Within a class:

- explicit `before`/`after` dependencies;
- then numeric priority;
- then stable `hook_id` ordering.

Cycles are rejected at registration time.

## 6. Execution and trust

### Trusted built-ins

Small, audited, version-pinned handlers may run in-process.

### External or project-local hooks

Run through a sandboxed Hook Runner with:

- no host shell;
- explicit filesystem/network policy;
- structured input/output only;
- timeout and resource limits;
- no raw secret access unless explicitly bound;
- canonical events and logs.

Project-local hooks are not discovered, parsed as executable definitions or run until the workspace trust gate succeeds.

## 7. Failure semantics

Every hook declares one of:

- **fail closed** — abort the operation;
- **fail open** — record failure and continue;
- **approval** — suspend and request operator decision.

Security, trust, capability and promotion validators default to fail closed. Telemetry observers default to fail open.

## 8. Result contract

A hook returns a typed result:

```json
{
  "decision": "continue | deny | approval_required | retry",
  "patch": [],
  "annotations": {},
  "messages": [],
  "artifact_refs": [],
  "reason": "",
  "evidence_refs": []
}
```

Only transformer/wrapper hooks may return schema-authorized patches. The Hook Runner never lets a handler mutate shared Python/JavaScript objects directly.

## 9. LangChain adapter

Map platform phases to LangChain middleware where appropriate:

- `agent.before_turn` / `agent.after_turn` ↔ agent node hooks;
- `model.before_call` / `model.after_call` ↔ model middleware;
- `tool.before_execute` / `tool.after_execute` ↔ tool middleware;
- wrapper hooks ↔ `wrap_model_call` / `wrap_tool_call` style adapters.

The Harness event, policy and timeout contracts remain authoritative. Framework callbacks are translated into Harness hook invocations and canonical events.

## 10. API and events

Minimum routes:

```text
GET    /api/v1/hooks
POST   /api/v1/hooks
GET    /api/v1/hooks/{hook_id}
POST   /api/v1/hooks/{hook_id}/versions
POST   /api/v1/hooks/{hook_id}/enable
POST   /api/v1/hooks/{hook_id}/disable
POST   /api/v1/hooks/{hook_id}/test
POST   /api/v1/hooks/simulate
DELETE /api/v1/hooks/{hook_id}
```

Events include definition/version/enable/disable plus:

- `HookInvocationRequested`;
- `HookInvocationStarted`;
- `HookInvocationCompleted`;
- `HookInvocationFailed`;
- `HookDecisionRecorded`;
- `HookPatchApplied`;
- `HookApprovalRequired`;
- `HookCycleRejected`.

## 11. UI

The configuration notebook contains a dedicated **Hooks** page, not a buried miscellaneous block.

It shows:

- lifecycle point;
- kind;
- source and trust;
- ordering;
- timeout/failure mode;
- synchronous/asynchronous mode;
- enabled/paused/error state;
- invocation metrics and recent failures;
- create, edit/new-version, clone, test, simulate, import, export and deprecate/remove actions.

## 12. Tests

- deterministic ordering;
- dependency/cycle rejection;
- timeout and cancellation;
- fail-open/fail-closed/approval behavior;
- schema-validated patches;
- event recursion protection;
- project hooks blocked before trust;
- sandbox isolation;
- LangChain adapter equivalence;
- replay determinism;
- UI create/test/simulate flows.
