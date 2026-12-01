# 14 — Glossary

**Agent Definition** — Versioned declarative contract for an agent.

**Agent Profile** — Constrained defaults/ceilings used to construct agents, especially ad hoc agents.

**Agent Instance** — Live runtime realization of a definition.

**Artifact** — Immutable promoted output with provenance.

**Canonical Event** — Durable fact in the event journal.

**Capability** — Permission to invoke a scoped tool/action.

**Capability Broker** — Service that validates and authorizes tool requests.

**Checkpoint** — Persisted LangGraph state used to resume/replay/fork.

**Context Manifest** — Source-linked record of one inference input package.

**Control Plane** — Authoritative system layer for lifecycle, policy, registries, scheduling, and events.

**Execution Envelope** — Immutable authorized job contract sent to the executor.

**Execution Manager** — Boundary that launches and controls sandbox jobs.

**Logical Model Profile** — Capability/policy request resolved to a concrete model.

**Memory Candidate** — Proposed durable memory awaiting validation/policy.

**NATS JetStream** — Delivery infrastructure for tasks/messages/notifications.

**Projection** — Query model derived from canonical events/state.

**Root Agent** — Top-level agent responsible for understanding the user's goal and assembling work.

**Run** — One durable execution of a user goal.

**Sandbox Profile** — Reusable execution isolation/resource policy.

**Service Agent** — Longer-lived agent with durable mailbox/task handling.

**Task Lease** — Time-bounded assignment of a task to an agent/worker.

**Tool Manifest** — Versioned contract describing a tool and its authority/execution needs.

**Taint** — Trust marker indicating content may influence behavior but lacks instruction authority.

**Workspace** — Durable project and policy boundary.

**Worktree** — Isolated Git working tree assigned to an agent.
