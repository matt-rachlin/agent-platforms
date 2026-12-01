# 07 — Context, Memory, Knowledge, Workspace, and Data

## 1. Definitions

### Context
The exact input package assembled for one model call.

### Working state
Current run/graph/task data needed to continue execution.

### Memory
Durable retained information that may be retrieved later.

### Knowledge source
An original document, repository, API, dataset, website, database, or artifact that can be searched with provenance.

### Workspace
Mutable files and repositories used to perform work.

### Artifact
Immutable promoted output.

## 2. Context Manifest

Every model call stores a context manifest containing:

- context manifest ID;
- model request ID;
- agent/run/task IDs;
- instruction sources;
- selected messages;
- graph/task state;
- files and ranges;
- tool result references;
- memory items;
- knowledge chunks;
- token estimate/allocation;
- transformations;
- redactions;
- trust/taint;
- citations/source IDs;
- content hashes.

The raw final prompt may be stored only if data policy permits. The manifest is always stored.

## 3. Assembly pipeline

1. Load platform and agent instructions.
2. Load task and graph state.
3. Resolve visibility scopes.
4. Gather relevant conversation/messages.
5. Gather selected files/artifacts/tool results.
6. Execute memory and knowledge retrieval.
7. Apply ACL/trust/taint filter.
8. Deduplicate.
9. Rerank.
10. Compress/summarize.
11. Allocate tokens by category.
12. Bind citations and source references.
13. Validate model limits.
14. Freeze context manifest.

## 4. Token budget policy

Suggested allocation ranges, configurable by agent/profile:

- instructions: 10–20%
- current task/plan/state: 10–20%
- recent conversation/messages: 15–25%
- working files/tool results: 20–40%
- retrieved knowledge/memory: 10–30%
- output reserve: model-specific

The assembler may violate ranges when required but records the reason.

## 5. Memory types

### Episodic
What happened: runs, outcomes, decisions, failures, observations.

### Semantic
Facts, concepts, entities, relationships, stable project knowledge.

### Procedural
Skills, playbooks, successful processes, tool usage, agent/team templates.

### Preference
Operator or workspace preferences explicitly authorized for retention.

### Shared team memory
Run/team-scoped facts and decisions.

### Private agent memory
Restricted state not automatically visible to peers.

## 6. Memory write lifecycle

1. Agent proposes memory candidate.
2. Candidate records source, evidence, confidence, scope, retention, and reason.
3. Policy checks authority and sensitivity.
4. Validator deduplicates and checks conflicts.
5. Optional operator approval.
6. Memory is stored/versioned.
7. Embedding/index updated.
8. Event emitted.
9. Later correction creates new version/tombstone; history remains auditable.

No automatic durable write of every conversation or model output.

## 7. Knowledge ingestion

Source registry records:

- source ID/version;
- URI/path;
- owner/workspace;
- media type;
- ACL;
- trust;
- ingestion status;
- hash;
- parser/chunker/embedding versions.

Pipeline:

- acquire;
- hash/deduplicate;
- parse/extract;
- normalize;
- segment;
- metadata/ACL;
- embed;
- index;
- validate;
- publish.

Every chunk links to exact source location.

## 8. Retrieval

Retrieval supports:

- lexical;
- vector;
- metadata filters;
- code-symbol retrieval;
- hybrid;
- reranking;
- time/run/task filters;
- source-type filters;
- trust/ACL filters.

Return source-linked results, never anonymous text.

## 9. Workspace layout

```text
/workspace/
├── projects/
│   └── <project>/
├── agents/
├── teams/
├── worktrees/
│   └── <agent-instance>/
├── runs/
│   └── <run-id>/
│       ├── manifests/
│       ├── checkpoints/
│       ├── logs/
│       ├── outputs/
│       └── scratch/
├── knowledge/
│   └── sources/
├── artifacts/
├── snapshots/
├── scratch/
└── .harness/
    ├── definitions/
    ├── policies/
    └── manifests/
```

## 10. Artifact store

Content-address artifacts by cryptographic hash.

Metadata:

- artifact ID;
- hash/size/media type;
- logical type;
- title/description;
- run/task/agent;
- producer model/tool;
- inputs/source refs;
- created time;
- immutable/promoted state;
- preview/export metadata;
- retention.

Artifact bytes are never mutated. New versions are new artifacts with lineage.

## 11. PostgreSQL model

Core tables:

- workspaces
- sessions
- conversations
- runs
- turns
- tasks
- task_dependencies
- agent_definitions
- agent_definition_versions
- agent_instances
- team_definitions
- team_instances
- graph_definitions
- model_providers
- models
- model_profiles
- model_requests
- tool_manifests
- tool_calls
- execution_jobs
- approvals
- events
- event_outbox
- read projections
- checkpoints
- messages
- memory_items
- knowledge_sources
- ingestion_jobs
- artifacts
- artifact_links
- budgets
- schedules
- worker_leases

## 12. Event journal

The events table is append-only.

Recommended fields:

- event ID;
- event kind/version;
- aggregate type/ID;
- workspace/run/turn/task/agent/team IDs;
- actor type/ID;
- correlation/causation IDs;
- sequence;
- timestamp;
- payload JSONB;
- metadata JSONB;
- previous hash;
- event hash.

Use a closed, versioned event vocabulary.

## 13. Projections

Create projections for:

- run summary;
- transcript;
- task board;
- live agents;
- approvals;
- cost;
- model/tool history;
- artifacts;
- workspace recent activity;
- observability timeline.

Projections are rebuildable from events and authoritative tables.

## 14. Backup and retention

- automated PostgreSQL backups;
- workspace snapshots;
- artifact/object backup;
- export workspace with manifests;
- configurable retention;
- memory deletion/tombstones;
- secret exclusion from backups unless encrypted;
- restore drills in acceptance testing.
