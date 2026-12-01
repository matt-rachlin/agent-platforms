# L3 — Agent runtime (LangGraph) milestone brief

**Branch:** `l3-runtime` (base `873e9b0`)
**Owner:** agent-runtime-engineer
**Scope:** wire `LangGraphRuntimeAdapter` to a real caller; durable checkpoints; interrupt +
restart recovery; dynamic child agents through Agent Factory; partial fan-out resume.

## 1. What changed

| Area | Change |
|---|---|
| Runtime selection | `PUNTY_RUNTIME` (`demo` \| `langgraph`), default `demo`. `api/app.build_runtime()` mounts one; `runtime.RuntimeAdapter` is the Protocol the control plane depends on. `runtime/demo.py` is byte-for-byte unchanged. |
| Graph adapter | `runtime/langgraph_adapter.py` now compiles a real root graph and is called from `runtime/graph_runtime.py`. Two attachment modes: tool-wrapped subagent node and a compiled child subgraph attached as a node (`build_child_subgraph`). |
| Runtime context | `runtime/context.py` — identifiers plus narrow clients (`EventEmitter`, `ModelClient`, `ToolClient`, `MailboxClient`, `CancellationToken`) and a frozen manifest. Nodes get no store, provider, or host handle. |
| Checkpoints | `runtime/checkpoints.py` — `CheckpointBackend` wraps `store/checkpoints.PuntyCheckpointSaver` (tables `graph_checkpoints`/`graph_checkpoint_writes`, migration `0002`) in an async surface, so graph state lives in the same authority store as lifecycle and events under both the SQLite and PostgreSQL adapters. Deterministic `run_id → thread_id` mapping. |
| Dynamic agents | `runtime/spawning.py` — `DynamicAgentSpawner` refuses over-broad proposals (`agent.rejected` + `CapabilityEscalation`) instead of silently intersecting, then delegates to `AgentFactory`. |
| Team plan | `runtime/plan.py` — declarative `TeamPlan`/`TaskSpec`/`ToolCallSpec`. No model-generated code is executed. |
| Cancellation | Cooperative token set by `ControlService.cancel_run`, polled at node boundaries, at every model/tool round boundary, and immediately after the model call returns. `cancel_run` resolves every non-terminal task and agent instance before the run becomes terminal, and refuses to re-terminate an already-terminal run. No canonical lifecycle event is appended after `run.cancelled`; one already-dispatched provider request may still land, and its `model.request_completed`/`model.usage_recorded` are kept for cost accounting. |
| Graph reachability | `PUNTY_TEAM_PLANNER` (`none` \| `default_team`), default `none`. `default_team_plan` is the sentinel for "no planner": with it in place `_process_message` returns before `_invoke_graph`, so the durable graph is entered only by `resume_thread`. |
| Dependency pin | `websockets>=15,<16` moved into base dependencies (see §3). `langgraph-checkpoint-sqlite>=3.1,<4` added to the `agents` extra. |
| Premade agents | `root-architect` gains `workspace.write`: a delegating root must hold what it delegates, since child grants are an intersection with the parent's effective set. |

## 2. Event vocabulary

No new event kinds. Everything emitted is from the closed 105-kind set: `graph.compiled`,
`graph.node_started|completed|failed`, `graph.interrupted`, `graph.resumed`,
`checkpoint.created`, `checkpoint.restored`, `run.interrupted`, `run.resumed`,
`agent.proposed`, `agent.rejected`, `agent.instance_waiting`, `agent.instance_cancelled`,
`capability.grant_computed`, `team.completed`, `task.started|cancelled`, plus the kinds the
demo runtime already emits. The per-run hash chain verifies after every scenario.

## 3. The websockets resolution

`uvicorn[standard]` requires `websockets>=10.4` and on its own resolves to 17.x.
`langgraph-sdk`, pulled in by the `agents` extra, pins `websockets>=14,<16`. Nothing
conflicts at install time — but the *installed major* silently depended on whether the extra
was requested, which is exactly the failure mode the plan's risk R1 named.

Resolution: pin `websockets>=15,<16` in the **base** dependency list so both install paths
resolve identically, and re-lock. `tests/test_dependency_pins.py` asserts the installed
major and starts a real uvicorn server on both `websockets-sansio` and `websockets`
implementations, exercising an HTTP request and a WebSocket echo. The ceiling is
langgraph-sdk's; revisit when it relaxes.

## 4. Status per the quality bar

- **Implemented and tested here:** runtime selection, graph compilation, both attachment
  modes, durable SQLite checkpointing, approval interrupt, cross-process restart recovery,
  partial fan-out resume, capability-attenuation refusal, cooperative cancellation,
  correlated events with a verified hash chain.
- **Implemented but not target-host validated:** nothing new in this milestone; the runtime
  runs entirely in-process against the existing local adapters.
- **Specified only:** Postgres checkpointer (blocked on `l2-postgres`), NATS-delivered
  resume commands, streaming token deltas to the event service, retry policy per node,
  service agents, per-thread subagent persistence mode.
- **Not carried out:** `BUILD_STATUS.md` is intentionally untouched — promotion owns it.
