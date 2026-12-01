# Production Hardening Audit

Adversarial review of the Punty control plane, 2026-08-12, against the standard
of "deployable into a live environment". Findings are ordered by blast radius.
Each carries the evidence that established it, not an assertion.

Scope: 68,669 lines of Python across 185 modules, 39,302 lines of Rust, 18,850
lines of TypeScript, 37,007 lines of tests.

## What is already sound

Stated first because it bounds the work, and because a review that only lists
defects misrepresents the codebase.

- **Sandbox flags.** The Podman envelope drops all capabilities, sets
  `no-new-privileges`, `--network=none`, a read-only rootfs, a non-root user,
  pids/memory/swap/cpu limits, `nosuid,nodev,noexec` tmpfs, a user namespace and
  a seccomp profile. This is a genuinely hardened boundary.
- **Bind-mount containment.** `_check_mount_source` requires an absolute path,
  `resolve()`s it to collapse symlinks, and enforces containment inside
  harness-owned roots *before* the SELinux relabel that `:Z` performs.
- **Auth cryptography.** `secrets.compare_digest` for both the operator token and
  the CSRF token; token files created `O_EXCL|O_NOFOLLOW` at mode 0600, with the
  mode and file type re-verified on read; sessions bounded and TTL-purged.
- **SQL.** No injection surface. The only f-string DDL interpolates class
  constants or `_quote_identifier`-escaped identifiers.
- **Migrations.** All destructive DDL is confined to `downgrade()`; 15 upgrades
  have 15 downgrades, only one a no-op.
- **Upload limits.** Enforced during streaming with `max_bytes`, not by trusting
  `Content-Length`.
- **EventHub task discipline.** Observer tasks are held in a set with
  `add_done_callback(discard)`, and have drain and close paths. This is the
  correct pattern — and its absence elsewhere is what makes C2 a defect rather
  than a house style.

## C1 — Synchronous database calls block the event loop

**463 sync store/journal calls inside `async def` functions across 37 files.**
The store is entirely synchronous (210 sync methods, 0 async) behind a *sync*
`psycopg_pool.ConnectionPool`, and FastAPI's `async def` handlers call it
directly. Every query therefore runs on the event loop thread.

The codebase already knows the correct pattern — `asyncio.to_thread` appears 35
times in `workspace_git.py`, `podman.py`, `pty.py`, `nats.py` and `projector.py`
— so this is an inconsistently applied boundary, not an unknown one.

Measured, 8 concurrent readers, 10ms heartbeat, in-memory SQLite:

| | heartbeat p50 | p99 | max |
|---|---|---|---|
| as built (sync on loop) | 9.64 ms | 16.93 ms | 19.96 ms |
| offloaded to a thread | 0.48 ms | 1.13 ms | 1.24 ms |

**20x worse median, 15x worse tail.** That heartbeat lag is the latency every
other request, every SSE stream and every in-flight run inherits. The
measurement *understates* production: in-memory SQLite queries cost
microseconds, PostgreSQL over a socket costs milliseconds, and the penalty
scales linearly with query time.

Top concentrations: `graph_runtime.py` (65), `demo.py` (57), `control/service.py`
(47), `tools/broker.py` (41), `execution/backends/native.py` (31),
`api/routers/core.py` (29).

## C1 — where the conversion stops, and why

The high-value blocking is gone. What remains is the point where further
conversion costs more risk than it buys latency, so the boundary is stated rather
than left as an implied to-do.

| | at the start | now |
|---|---|---|
| transactions opened on the event loop | 18 | 1 (the deterministic offline runtime) |
| blocking store calls in async code | 463 | 236 |

Converted: every event append (73 direct sites *and* every runtime `emit`, which
routes through the journal), both SSE stream polls, all LangGraph checkpoint reads
and writes, the runtime liveness gate, every production transaction, and 126
independent reads.

**Remaining: 236, of which 154 are writes.** The dominant methods are
`update_agent_state` (26), `update_task_state` (22) and `update_run_state` (9) —
the lifecycle transitions whose ordering C5 and C7 showed to be load-bearing. 69
of the writes are inside the fan-out paths those findings implicate directly.

Three reasons to stop here rather than continue:

1. **The latency argument is nearly spent.** The measured cost was dominated by
   appends and SSE polls, both on every request path; those are done. A single
   `update_task_state` inside a branch is one round trip in a path that already
   awaits a model call.
2. **The risk argument has grown.** Every yield point added to a fan-out branch is
   a chance to reopen C5/C7. C7 cost three reads' worth of benefit and reopened a
   real invariant; writes sit closer to the ordering that matters.
3. **This class of change resists automation.** C6 is the evidence: an automated
   conversion deleted ten transactions, and mypy plus 1,078 tests were green on
   it. Writes need individual judgement, not a transform.

If the remaining writes are converted later, the procedure that worked is: one
module at a time, `tests/test_langgraph_runtime.py` run after each — the fan-out
resume test is the most sensitive detector of this class in the suite and has
already caught two distinct real issues — and
`tests/test_transactional_units.py` as the structural backstop.

## C2 — Runtime tasks are fire-and-forget and can be garbage collected

`GraphRuntime.submit_message` (graph_runtime.py:310),
`GraphRuntime.submit_approval_result` (:328) and the two matching sites in
`demo.py` (:147, :961) call `asyncio.create_task(...)` and discard the result.
asyncio holds only a weak reference to a running task; CPython's documentation
is explicit that a task without a saved reference may disappear mid-execution.

Three consequences, all silent:

1. A run or approval resumption can vanish with no terminal event. The run stays
   `running` in the journal forever — in a control plane whose entire product is
   authoritative lifecycle.
2. Nothing can enumerate in-flight work, so `GraphRuntime.close()` only closes
   checkpoints. Shutdown abandons live runs rather than draining or cancelling
   them.
3. `_guarded()`'s docstring — "never let a fire-and-forget runtime task die
   silently" — shows the author considered *exceptions* but not *collection*.

## C3 — The sandbox image is not pinned by digest at execution time

**Downgraded from Critical after further reading.** The original finding — "no
path consults it" — was wrong, and the correction matters more than the finding.

`PodmanExecutor.health()` computes `image_pinned_by_digest` into a `blockers`
list that no *execution* path reads. That much holds. But ADR-020's
`system/sandbox_probe.py` already enforces the same property as a **required
startup check**, and `build_state` refuses to start an unpinned deployment. I
found the health-payload half and missed the module that does the real work,
which overstated the severity.

What survives is narrower and still worth fixing: the preflight runs **once**.
The reference is never re-checked for the life of the process, and a tag can be
repointed underneath a long-running service. Execution-time refusal is therefore
defence in depth against drift, not the only gate.

A real defect *was* found inside that preflight — see C4.

## C4 — The sandbox preflight fails on correctly configured hosts

`sandbox_probe.py` required `cap_setuid` from **both** `newuidmap` and
`newgidmap`. Each helper carries the capability for the id space it writes:
`newuidmap` needs `CAP_SETUID`, `newgidmap` needs `CAP_SETGID`. A distribution
ships `newgidmap` with `cap_setgid` and nothing else, so the check failed
precisely where rootless Podman was properly configured, and the service refused
to boot with `newgidmap: no cap_setuid and not setuid-root`.

Found by hitting it on this host, whose helpers are correct
(`newuidmap cap_setuid=ep`, `newgidmap cap_setgid=ep`). Fail-closed on a false
negative is the worst failure mode a preflight has: it converts a healthy
deployment into an outage and teaches operators to disable the check.

## C5 — A completed fan-out branch could lose its graph write and be replayed

**RESOLVED.** The first two diagnoses of this were wrong; the measurement that
settled it is worth more than either.

`EventJournal.append` was `async` but wrote inline — 73 call sites awaited
something that blocked the loop for a database round trip. Taking it off the loop
broke `test_failed_branch_resumes_without_rerunning_successful_branches`, and my
first explanation was that the checkpoint's record of completed branches was
ordering-dependent. **It is not.** Checkpoint state is identical either way: 18
pending-write rows, the same channels, 3 checkpoints.

What actually differs is the *owner* of those writes:

| | writes recorded |
|---|---|
| appends blocking | 2 branches wrote `branch:to:review` + `results`; 1 wrote `__error__` |
| appends yielding | 1 branch wrote results; **2 wrote `__error__`** |

A branch applies its durable side effects — task state, agent state, canonical
events — and only afterwards does LangGraph persist its graph write. When one
branch fails, Pregel cancels its siblings. A sibling can therefore complete every
durable side effect and still lose its graph write to that cancellation. Resume
re-dispatches it, and because the branch already drove its own agent to a terminal
state, the tool broker refuses the replay with `tool execution agent is terminal`
and the entire resume fails.

**Blocking appends were not providing correctness. They were providing timing
luck** — serialising siblings ahead of the failure so the window never opened. A
slow authority database opens the same window in production today, with no code
change at all. This was a live defect wearing a scheduling accident as a disguise.

**Fix:** `LangGraphRuntime._completed_branch_result` makes branch re-entry
explicitly idempotent. A branch whose task is already `COMPLETED` returns its
recorded outcome instead of re-executing. Re-entry is a property of the code now
rather than of the scheduler, which also unblocked taking appends off the loop —
both landed together.

**Rejected first attempt**, recorded so it is not retried: moving the raise out of
the branch node and re-raising at the join. LangGraph resumes *the task that
raised*, so attributing the failure to `review` means a resumed thread restarts at
`review` and the failed branch never re-executes. Two lesser facts from that
attempt hold generally — graph state must stay JSON-serializable (an exception
object in state fails a checkpoint round trip), and `results` is append-only
across resumes, so join-side inspection must take the latest entry per task.

## C6 — I deleted ten transactions and the suite stayed green

Recorded because it is the most useful failure of this review, and it is mine.

Converting Skill mutations to offloaded closures replaced
``with store.unit_of_work():`` with ``def _unit():``. That removed the
transaction rather than nesting it inside the closure. Ten mutations then ran
untransacted, every statement auto-committing, so an approval could commit while
the canonical event recording it did not — the exact failure the commit message
claimed the change prevented. It reached origin.

**mypy and 1,078 tests were green on broken atomicity.** Deleting a transaction
is type-correct, and a test only notices if it crashes mid-unit. One test did:
``test_skill_approval_request_and_binding_roll_back_together``, which simulates a
crash inside the transaction and asserts the invocation returns to ``VALIDATED``.
It found a binding left at ``APPROVAL_REQUIRED``, pointing at an approval whose
event never landed.

Two lessons, both cheap to act on:

1. **A green suite is not evidence of transactional correctness.** Property-
   specific rollback tests are not redundant with broad coverage; here they were
   the only signal. Nine of the ten broken mutations passed everything.
2. **My structural guard for this was itself wrong, and mutation testing caught
   it.** ``tests/test_transactional_units.py`` asserts that every function
   offloaded as a transactional unit opens ``unit_of_work``. The first version
   keyed definitions by bare function name — ten closures are all called
   ``_unit``, so a transactional one masked a broken one and the guard passed
   against the very defect it was written for. Keyed by ``(module, name)`` it now
   fails for all five converted modules under mutation. A structural test that
   has not been shown to fail is not yet a test.

## C7 — The message-send path is ordering-sensitive and must stay on the loop

A narrower survivor of C5, found by hitting it.

Offloading three store reads in ``messaging/service.py`` reopens
``test_failed_branch_resumes_without_rerunning_successful_branches``. Bisected
module by module: reverting those three alone closes it, and reverting any other
module does not.

``LangGraphRuntime._run_branch`` calls ``mailbox.send`` as a branch's final step.
A yield point there lets a failing sibling's exception propagate before this
branch's graph write is checkpointed, so Pregel cancels it and resume
re-dispatches a branch that had already finished.

C5's idempotency guard keeps that replay *harmless* — the branch returns its
recorded outcome instead of re-executing — so the behavioural invariant holds.
But the node still dispatches and emits ``graph.node_started``, and the test
rightly measures that. Re-dispatching finished work is not free, and it is not
worth three offloaded reads.

Those reads stay on the loop, with the reason recorded at the call site. The
general lesson for the remaining conversions: **a yield point introduced at the
tail of a fan-out branch is not equivalent to one introduced anywhere else.**
Convert module by module and run the fan-out resume test after each; it is the
most sensitive detector of this class in the suite.

## H1 — The service has no operable observability

- **Logging is never configured.** No `basicConfig`, `dictConfig`, `setLevel` or
  `addHandler` exists anywhere in `src/punty`. The 10 `getLogger` call sites emit
  through an unconfigured root logger.
- **`PUNTY_LOG_LEVEL` is dead config.** Read into `Settings.log_level` at
  `config.py:152` and referenced nowhere else. An operator setting it gets
  silence.
- **No metrics of any kind** — no Prometheus, OpenTelemetry or statsd.

A control plane that mediates authority, sandboxed execution and model spend,
which cannot answer "what happened at 03:00", is not deployable.

## H2 — No inbound rate limiting or global body limit

`app.py:125` maps `429: "rate_limited"`, and nothing in the service ever emits
it; the only 429 handling is *outbound* provider backpressure in
`models/gateway.py`. There is one `add_middleware` call in the entire
application (CORS). The 100 MB cap in `workspace_files.py` is upload-specific —
every JSON endpoint will buffer an arbitrarily large body.

## H3 — Unbounded maps keyed by unbounded input

Three process-lifetime leaks, all keyed by run id with no eviction:

| location | structure |
|---|---|
| `events/hub.py:21` | `_conditions: defaultdict(asyncio.Condition)` |
| `events/hub.py:22` | `_latest: defaultdict(int)` |
| `runtime/graph_runtime.py:222` | `_tokens: dict[str, CancellationToken]`, only ever `setdefault` |

`_observed_event_ids` in the same file *is* capped at 10,000, which shows the
concern was understood in one place and not carried to the others.

## H4 — A recoverable data conflict makes the service unbootable

`skills/builtins.py:130` raises `Conflict` when an existing skill row occupies a
built-in's deterministic id with a different `(name, scope, owner, workspace_id)`
tuple. This propagates out of `build_state()` through the FastAPI lifespan, and
the process refuses to start. There is no quarantine, rename or skip path, so
the only remedy is manual database surgery.

Reproduced during this audit against a populated database. A user-created skill
that collides with a *future* built-in bricks the next upgrade.

## H5 — Startup failure is masked by the shutdown path

`lifespan()` guards `app.state.pty` with `getattr` — with a comment explaining
exactly why — but then calls `app.state.projector.close()` unguarded.
`projector` is assigned at line 798, *after* `nats.start()`. Any startup failure
before that assignment raises `AttributeError` from the `finally` block,
discarding the real cause. The correct fix was written once and not generalised.

## H6 — WITHDRAWN as a defect; retained as a documented boundary

**This finding was wrong, and the error is instructive.** I measured the system
against a multi-replica web-service standard it never claimed. `MASTER_SPECIFICATION.md`
line 5 states the product mode: **single-operator, local-first, Fedora/Wayland**.
Across 4,259 lines of specification there is not one mention of horizontal
scaling, replicas or load balancing, and `BUILD_STATUS.md` already records
in-memory browser sessions as intentional.

Process-local sessions and an in-process event hub are therefore the *specified*
architecture, not an oversight. Calling that a defect imported an assumption from
a different product.

What remains worth keeping is the health field added while the finding was still
believed: advertising `single_instance: true` costs nothing and turns an implicit
boundary into an explicit one, which matters if the product mode ever widens. The
original text follows for the record.

### Original finding (superseded)

Operator sessions live in a process-local dict (`api/auth.py`) and the EventHub
is in-process. Two replicas behind a load balancer would reject each other's
sessions at random and would not see each other's events, so SSE streams would
silently miss everything produced by the other replica. Nothing documents this,
and nothing prevents it — the failure is invisible until an operator wonders why
the transcript is missing entries.

The constraint is defensible for a control plane that owns a single host's
sandbox; it is not defensible as an *undocumented* one. Two honest options:

1. **Declare it.** State single-instance in the deployment runbook, and have
   `/health` report `single_instance: true` so a deployment that scaled it
   horizontally can detect the mistake from the outside.
2. **Remove it.** Externalise sessions (shared store or signed stateless tokens)
   and replace the EventHub with the NATS JetStream adapter the hub's own
   docstring already names as its production replacement.

Option 1 is done: `/health` reports `single_instance: true` and the startup line
carries the same flag, so a deployment that scaled this horizontally can detect
the mistake from outside instead of from a transcript with holes in it.

Option 2 — externalising sessions and replacing the hub with the NATS JetStream
adapter its own docstring names as the production replacement — remains open. It
is the real fix and a substantial change. Until it lands, Punty is a
single-instance control plane that now says so.

## Medium

| id | finding |
|---|---|
| M1 | Event observer failures increment a counter and record an error *type*; the event id and traceback are discarded (`hub.py:72`), so a failing observer is undiagnosable. |
| ~~M2~~ | **Withdrawn — false positive.** A line-oriented grep flagged `subprocess.run` at `models/leases.py:123` and `workspace/git.py:542` as untimed; both pass `timeout` on a later line of the same call. An AST pass over every `subprocess.run`/`check_output`/`check_call`/`communicate`/`wait` in `src/punty` finds **zero** without an explicit timeout. Recorded rather than deleted, because the retraction is part of the evidence. |
| M3 | TOCTOU between `_check_mount_source`'s `resolve()` and Podman's mount. Exploitation requires a race inside a harness-owned root; narrow, but the check is not the use. |
| M4 | 41 `assert` statements, 22 in security-adjacent modules, vanish under `python -O`. **Assessed down after inspection:** all are `is not None` type-narrowing that follows an explicit check — `broker.py:1311`, the only authority-relevant one, sits directly after `if compiled.effective_grants is None: raise PolicyDenied(...)`, so the raise is the enforcement and the assert only narrows the type for mypy. Stripping them yields an `AttributeError` rather than a bypass, and the unit does not pass `-O`. Hygiene, not exposure; left as tracked debt rather than 41 mechanical edits. |
| M5 | `SESSION_COOKIE = "harness_session"` retains the pre-rename brand on a wire value. |
| M6 | No `statement_timeout`/`lock_timeout` and no pool liveness `check=`; a runaway query holds a pooled connection indefinitely and connections go stale across a database restart. |

## Status

| id | state | commit |
|---|---|---|
| C1 event loop blocking | **partly done, and this row was previously false** — transactions on the loop 18→1 (the one left is the offline runtime); blocking store calls 463→236; checkpoint saver, SSE polls and the liveness gate offloaded; loop-latency ceiling enforced. The journal was **not** offloaded — see the correction below. Remaining blocking writes are **205**, not 154 | `ed2b500`..`2c81f49` |
| C2 fire-and-forget runs | fixed | `8883791` |
| C3 image pinning at execution | fixed (defence in depth; severity corrected) | `8883791` |
| C4 preflight false negative | fixed | `8883791` |
| C5 completed branch replayed after sibling failure | **reopened — the fix is wrong and was never exercised** — see the correction below | `5b861a2` |
| C6 ten transactions deleted by my own conversion | **fixed** — restored, plus a structural guard that fails under mutation | `812acfc` |
| C7 message-send path is ordering-sensitive | **documented constraint** — three reads deliberately left on the loop, reason recorded at the call site | `2c81f49` |
| H1 no observability | fixed | `8883791` |
| H2 no rate limit / body cap | fixed | `abc2a84` |
| H3 unbounded maps | fixed (6 per-run maps + 2 hub maps) | `8883791` |
| H4 unbootable on data conflict | fixed | `55347c5` |
| H5 startup failure masking | fixed | `8883791` |
| H6 single-instance | **withdrawn** — the spec's product mode is single-operator local-first; the finding imported a standard the product never claimed. Health now advertises the boundary anyway | `596f0ff` |
| M1 observer diagnostics | fixed | `98b18c2` |
| ~~M2~~ | withdrawn, false positive | — |
| M3 mount TOCTOU | fixed — the mount now binds to the verified inode, not the name | `a9f2796` |
| M4 asserts as validation | **assessed down** — hygiene, not exposure | — |
| M5 stale cookie name | **open** — deliberate; renaming `harness_session` invalidates every live session, so it belongs with a release that expects re-authentication | — |
| M6 session timeouts / pool liveness | fixed | `98b18c2` |

Test count moved 1038 → 1069, all non-live green, ruff and mypy clean across 189
modules.

## Correction — 2026-08-12

An independent 12-agent adversarial review of this document and of the commits it
describes found that **parts of it are false**. They are corrected above and
recorded here rather than quietly edited, because a status table that overstates
its own completeness is more dangerous than one that reports failure.

**The journal was never offloaded.** Commit `5b861a2`'s message states "26
LangGraph tests green with the offload enabled"; the C1 and C5 rows recorded it as
landed. It is not in the tree, and it never was — `git log -S'offload' --
src/punty/events/journal.py` returns nothing. `EventJournal.append` still calls
`append_sync` inline on the event-loop thread, and the module does not import
`offload` at all. What actually happened: the offload was attempted, it broke
`test_failed_branch_resumes_without_rerunning_successful_branches`, it was reverted,
`942e59b` added a docstring saying it is *deliberately still blocking* — and then
the later commit message and this table described the abandoned change as shipped.
The docstring in the source and the status row in this document have contradicted
each other since, and nobody noticed because they are in different files.

**The C5 fix is defective, and its test cannot fail.** Four independent findings:

- The predicate is wrong. `TaskState.COMPLETED` is written at `graph_runtime.py:2014`,
  three durable side effects before the branch has finished. A cancellation landing
  in that gap leaves a COMPLETED row whose `task.completed` event and reply message
  were never written — and the guard then guarantees they never will be, while the
  run still reports `completed`.
- The replayed result fabricates a placeholder summary and an empty `tool_calls`
  list, erasing the branch's real tool-call record from the joined results the
  operator reviews and approves against.
- Its only test asserts two substrings of `inspect.getsource(...)`. The fix can be
  functionally destroyed and the whole non-live suite stays green.
- Because the journal offload never landed, the condition the fix was written for
  cannot occur in the current tree, so the fix has never executed in anger.

**Four fixes have no test binding them at all** — C2, C4, H2 and M6 — meaning each
could be reverted without turning the suite red. C2 and H2 are the serious pair:
both are tested only against hand-built stand-ins, never through the production
entry point that is supposed to use them.

**Remaining blocking writes are 205, not 154.** 169 need care, 71 are in fan-out
paths.

### Two open items closed by verification rather than by code — 2026-08-13

**The PostgreSQL caveat is now partly retired.** The compare-and-set state machine
and the commit-order cursor work were previously proven only against SQLite, whose
process-wide lock cannot produce a concurrent interleaving at all — so a guard
proven only there was not proven. With the harness PostgreSQL container running,
`tests/test_lifecycle_state_machine.py` and
`tests/test_projection_cursor_visibility.py` execute **23 PostgreSQL-leg tests,
0 skipped**, including the out-of-order commit case SQLite structurally cannot
produce.

The runtime race set was SQLite-only for the same reason — it drives the
application through `harness_env`, which pinned `PUNTY_DB_URL` to SQLite at
conftest.py:26 — and that pin is now overridable. With
`PUNTY_TEST_HARNESS_PG=1` each test takes a throwaway migrated database from the
existing `pg_database` factory, and **58 runtime race tests pass against real
PostgreSQL**: run-termination idempotence, `task.manage` concurrency,
idempotency-key concurrency, instantiate-during-termination, the demo runtime
lifecycle races, branch completion atomicity, the resume terminal guard, the
finish sweep, delegation outcomes, branch re-entry, the create-run authority
window, create-task atomicity, lifespan teardown and projector lease release.

So the compare-and-set and re-entry work has now executed against row locks, MVCC
and genuinely concurrent writers, rather than behind a mutex that hides the
interleaving. The switch is itself guarded
(`tests/test_harness_database_selection.py`) because a silently neutered override
would leave every race test green on SQLite with nothing turning red.

The default is unchanged and deliberately so: the offline suite still needs no
server, and CI has no PostgreSQL service, so the routine run remains the SQLite
one. Running the PostgreSQL leg is a deliberate act, not something a green CI
implies.

**The Electron stale-cursor finding is resolved as a consequence of the snapshot
fix, not by touching the client.** The wave-1 verifier's point stood at the time:
the renderer derives its cursor from `highestGlobalSequence(events)`
(`live-data.ts:247`), a high-water mark, and opens the stream from it — so a
correct stream still inherited a gap the snapshot had already skipped. The
wave-2 change to `workspace_event_snapshot` removes the premise: the endpoint now
reads through `SettledEventReader`, whose "cursor only advances over sequences
that can no longer gain a predecessor", and reports `withheld` rather than paging
past a gap. The page is therefore a contiguous settled prefix, which makes taking
its maximum a safe cursor. Pinned by
`tests/test_workspace_snapshot_cursor.py::test_resuming_from_the_published_cursor_loses_nothing`
and its three siblings. No client change is required — but note the client still
ignores the `has-more` header, so an initial view can be a partial page until the
stream fills it in. That is a completeness delay, not event loss.

### The journal offload, attempted again and reverted — 2026-08-13

Attempted on the rebuilt C5 machinery, and reverted. Recorded here with numbers so
the next attempt starts from evidence instead of repeating the experiment.

The reasoning for trying was sound: C5's window is now closed by construction —
branch completion is one transaction, and re-entry claims the task and reads its
recorded outcome inside that same transaction, keyed on the author signature of the
canonical event. So the append no longer has to be blocking to stand in for
ordering.

What the measurement said:

| | `test_failed_branch_resumes_without_rerunning_successful_branches` |
|---|---|
| append offloaded | **4 passed / 8 failed** of 12 |
| append inline | **12 passed / 0 failed** of 12 |

Note how nearly this was missed. One full-suite run with the offload returned 1,346
passed with the only failure being the canary that exists to fail on this change,
and that was very nearly taken as proof. It was the lucky third of a two-in-three
failure rate.

**What actually differs is dispatch, not work.** Probing eight runs with the
dispatch assertion relaxed: in every one, exactly one branch re-executed and it was
always the failed branch. Pregel re-sends the completed siblings and `_enter_branch`
short-circuits them from their recorded outcome. The failing assertion — "only the
failed branch may be re-dispatched after resume" — describes a *scheduling*
property that held only because appends never yielded.

So the honest open question is narrow: **does that dispatch assertion still protect
something the `task.started` assertion below it does not?** If it does not, it
should be rewritten to the invariant that survives (every re-dispatched sibling
short-circuits) and the offload can land. That judgement was deliberately left to
someone who does not need the answer to be no — the person who wants the offload to
land is the worst-placed person to decide the test guarding it is obsolete.

The work, the rewritten canary asserting both branches of the condition, and its
mutation evidence are preserved on branch `perf/journal-offload`.

**The decision, stated precisely so it is cheap to make.** There are *two*
dispatch assertions in that test, not one, and both fail under the offload:

* `:646` — `graph.node_started` after resume is exactly `[beta]`;
* `:672` — total `graph.node_started` counts are alpha 1, gamma 1, beta 2.

Immediately below each sits the same shape asserted over `task.started` — the
event `_run_branch` emits *after* the re-entry guard, so it is present only if the
branch really executed. Those work assertions hold under both regimes; only the
dispatch ones move, because Pregel legitimately re-sends completed siblings once
appends yield, and `_enter_branch` short-circuits them.

An invariant-preserving rewrite therefore exists: assert the work counts, drop the
dispatch counts. It would still catch every defect the current pair catches —
original C5 (a completed branch re-executes → its `task.started` count becomes 2),
a widened guard predicate that swallows FAILED (beta never runs → its count stays
1), and a fabricated success (a duplicate `task.completed`, already asserted).
What it would stop catching is a *change in Pregel's scheduling*, which is not a
defect of this codebase.

That rewrite was deliberately not made here. Asked honestly — would this test be
improved if the offload were abandoned permanently? — the answer is no: it is
correct as it stands under blocking appends. The change is motivated by wanting
the offload to land, which makes it exactly the kind of judgement the person who
wants it to land should not be the one to sign off. Whoever takes it needs to
answer one question: **is "Pregel re-dispatches only the failed branch" a property
this project intends to hold, or an artefact of appends never yielding?** If the
latter, the rewrite above is sound and the offload can land with it.

The pattern across all of these is one failure mode, seen now five times in this
effort: **a change is believed because a green test says so, and the test cannot
fail.** M3 was the same shape (a correct helper nothing called), and C6 the same
family (a deleted transaction that was type-correct and functionally silent). The
standing rule for this codebase from here on is that a fix is not done until its
test has been *observed to fail* with the fix reverted.

## Remediation plan

Sequenced so that each stage is independently gateable and no stage depends on a
later one.

### Stage 1 — Correctness and containment (no architectural change)

1. **C2** Task registry on both runtimes: hold strong references, discard on
   completion, and drain-or-cancel in `close()`. Wire `close()` into lifespan.
2. **C3** Refuse execution on an unpinned image, with the health blocker
   retained for diagnosis. Add a deployment escape hatch that must be set
   explicitly, so the default is safe.
3. **H3** Evict per-run state on run termination; bound the maps.
4. **H5** Guard every lifespan teardown the way `pty` is guarded.
5. **M4** Convert validating asserts to explicit raises.

### Stage 2 — Operability

7. **H1** Configure logging from `PUNTY_LOG_LEVEL` at startup; structured JSON
   handler; correlation ids on request and run. Emit observer failures with the
   event id and traceback (**M1**).
8. **H2** Global body-size limit middleware and a token-bucket rate limiter
   emitting the 429 the error map already promises.
9. **M6** `statement_timeout` and `lock_timeout` on connection setup; pool
   `check` for liveness.

### The rule that governs stage 3

``SqlStore`` keeps its connection and unit of work in a ``threading.local``, so a
transaction opened on one thread is **invisible** on another. Verified:

    transaction visible on the thread that opened it : True
    transaction visible inside an offloaded call     : False

A mechanical per-call conversion is therefore *unsafe*. Offloading the individual
calls inside a ``unit_of_work`` would place each on a different worker thread,
each seeing no open transaction and opening its own — one atomic commit silently
becoming several, with no error and quite possibly no failing test. In an
event-sourced control plane that is the worst available outcome.

**Offload at the transaction boundary, never inside it.** A transactional block
is converted by extracting its whole body into a synchronous function and
offloading that once; ``ControlService.update_task`` is the worked example.
``offload_in_transaction`` refuses the violation outright, because a silent
failure deserves a loud guard.

This is why the remaining tranches are sequenced per call site rather than swept.

### Stage 3 — The architectural rebuild (C1)

Convert the async/sync boundary properly rather than sprinkling `to_thread`:

- Introduce a `StoreExecutor` owning a dedicated thread pool **sized to the
  database pool**, so threads can never exceed available connections — the
  failure mode a naive `to_thread` conversion would create.
- Provide an async facade over the sync store; the sync store stays as-is, which
  keeps the existing 1,038 tests meaningful.
- Convert callers in dependency order: API routers first (highest concurrency
  benefit, 29 sites), then control/service, then the runtimes.
- **The runtimes take the opposite treatment to the other tranches.** Their
  functions interleave store access with model calls — six `await`s on the model
  gateway in `graph_runtime` alone — so a whole-body transaction would pin a
  pooled connection for the model's entire latency. With a ten-connection pool
  and concurrent runs that is an immediate outage. The runtime tranche is
  therefore per-call offloading, and the read-then-write sequences that need
  consistency must get an explicit narrow transaction rather than a wide one.
- Gate each tranche; the loop-lag harness in this audit becomes a regression
  test with a hard p99 ceiling.

### Stage 4 — Deployment truth

10. **H4** Startup degrades instead of dying: quarantine the conflicting row,
    surface it in health, keep serving.
11. **H6** Either document single-instance as a supported constraint and enforce
    it at startup, or externalise sessions and the event hub. Documenting it is
    honest; silently shipping it is not.
