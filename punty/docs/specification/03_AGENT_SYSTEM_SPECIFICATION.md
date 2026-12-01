# 03 — Agent System Specification

## 1. Agent sources

The registry supports:

- built-in premade agents;
- workspace agents;
- user agents;
- imported signed packages;
- ad hoc proposals;
- external/service agents;
- deprecated historical versions.

All sources resolve into one canonical Agent Definition schema.

## 2. Agent Definition

An Agent Definition includes:

### Identity
- ID
- version
- name
- title
- description
- source
- owner
- tags
- status
- compatibility version

### Intent and contract
- role/purpose
- instructions
- input schema
- output schema
- evidence requirements
- acceptance criteria
- completion/failure signals

### Intelligence
- logical model policy
- provider allow/deny
- required capabilities
- structured-output policy
- context policy
- memory policy
- skills/procedure modules

### Capability and environment
- tool grants
- MCP grants
- API scopes
- workspace mode/mounts
- sandbox profile
- network policy
- secret references
- resource profile

### Delegation and lifecycle
- may spawn
- allowed agent selectors/templates
- maximum depth/children/concurrency
- message types
- handoff policy
- attachment mode
- graph/loop implementation
- persistence mode
- budgets
- retries/timeouts
- evaluation suite
- promotion policy

## 3. Agent profile and template

Use two reusable concepts:

### Agent Template
A full reusable definition suitable for direct instantiation.

### Agent Profile
A constrained policy bundle that ad hoc proposals may extend. A profile defines ceilings and defaults for models, tools, network, workspace, memory, budgets, and delegation.

Ad hoc agents must be based on a profile. They cannot supply arbitrary executable code in v1.

## 4. Agent proposal

A parent submits:

- proposed name and purpose;
- task;
- desired model capabilities;
- requested tools;
- context sources;
- output contract;
- expected lifetime;
- requested budget;
- base profile/template;
- reason an existing agent is insufficient.

The Agent Factory may:

- accept;
- reject;
- reduce grants;
- substitute a model;
- require approval;
- map to an existing template;
- create an ephemeral definition version.

## 5. Capability attenuation

```text
effective capabilities =
global policy
∩ workspace policy
∩ operator grant
∩ parent effective capabilities
∩ base profile
∩ requested capabilities
```

A child cannot receive:

- a tool unavailable to the parent unless operator policy explicitly authorizes factory escalation;
- broader filesystem scope;
- broader network scope;
- more sensitive secrets;
- greater delegation depth;
- a larger budget than permitted.

For v1, automatic factory escalation is disabled. Operator approval is required to exceed the parent's ceiling.

## 6. Runtime Agent Instance

Persist:

- instance ID;
- definition ID/version;
- run ID;
- parent instance;
- team instance;
- task lease;
- graph/thread/checkpoint;
- runtime worker;
- mailbox;
- state;
- current model route;
- workspace/worktree/sandbox;
- budget counters;
- created/started/heartbeat/ended timestamps;
- termination reason.

States:

- proposed
- validating
- awaiting approval
- ready
- starting
- running
- waiting
- interrupted
- completing
- completed
- failed
- cancelled
- expired
- archived

Every transition is validated and evented.

## 7. Attachment modes

### Tool-wrapped subagent
Parent invokes the agent as a tool. Good for isolated one-off work and dynamic selection. Internal state is less directly inspectable if hidden behind tool indirection.

### Static graph node/subgraph
Agent is part of the compiled graph. Good for inspection, interrupts, joins, and durable nested state.

### Dynamic graph node
Agent is compiled into a run-specific graph after factory validation.

### Service agent
Longer-lived agent with a durable mailbox. It receives tasks from multiple runs under policy.

V1 must support tool-wrapped and static/dynamic subgraph modes. Service agents may be implemented after core dynamic agents.

## 8. Persistence modes

- per-invocation: default for independent subagent calls;
- per-thread: state retained across calls within a thread;
- stateless: plain function-like invocation without checkpointing;
- harness-durable: state/mailbox managed outside a single graph.

The definition must state the mode.

## 9. Team definitions

A Team Definition includes:

- ID/version/name;
- topology;
- root agent selector;
- member selectors or slots;
- task routing rules;
- message protocol;
- graph composition;
- join/synthesis;
- evaluators;
- retry/failure/cancellation;
- budgets and concurrency;
- capability ceiling.

Supported topologies:

- hierarchical;
- router;
- pipeline;
- fan-out/fan-in;
- planner/executor;
- peer network;
- handoff/swarm;
- debate/jury;
- nested team.

## 10. Messages

Agent messages are typed domain records, not arbitrary chat strings.

Types:

- request
- response
- delegate
- inform
- challenge
- review_request
- review_result
- handoff
- status
- cancel
- broadcast
- subscribe
- artifact_reference
- context_reference

Each message includes sender, recipient, run, task, correlation, causation, payload schema, references, priority, TTL, and delivery state.

## 11. Agent Factory API

Core operations:

- validate definition;
- resolve effective manifest;
- create definition version;
- instantiate agent;
- instantiate team;
- inspect effective grants;
- cancel instance;
- promote ad hoc definition;
- evaluate definition;
- deprecate version.

## 12. Premade v1 agents

Ship at least:

- Root Architect
- Planner
- Researcher
- Implementation Engineer
- Test Engineer
- Code Reviewer
- Security Reviewer
- Documentation Engineer
- Integration Engineer
- Context Curator
- Data Analyst
- Browser Researcher

Premades are examples and utilities, not fixed runtime slots.

## 13. Promotion

An ad hoc agent may be promoted only when:

- operator requests promotion;
- definition is normalized;
- secrets and workspace-specific paths are removed;
- evaluation suite exists;
- minimum fixtures pass;
- capability review passes;
- documentation exists;
- version is assigned.

Promotion creates a new reusable definition; it does not mutate the historical ad hoc definition.
