# 06 — Tool, Capability, Execution, and Security Specification

## 1. Core rule

A model never executes a tool directly. It emits a typed tool request. The Capability Broker resolves the manifest, validates arguments, computes the effective grant, applies policy and approvals, then issues a signed execution envelope to the Execution Manager.

## 2. Tool Manifest

Every tool declares:

- tool ID and version;
- name/description;
- input JSON Schema;
- output JSON Schema;
- implementation adapter;
- execution backend;
- side-effect class;
- idempotency behavior;
- retry behavior;
- timeout/default resources;
- required filesystem scopes;
- network scopes;
- secret dependencies;
- trust class;
- result trust/taint behavior;
- artifact behavior;
- health check;
- compatibility version.

Side-effect classes:

- `read_only`
- `workspace_write`
- `external_read`
- `external_write`
- `host_control`
- `credentialed_action`
- `destructive`

## 3. Capability grants

A grant is explicit and scoped by:

- tool or tool selector;
- actions;
- workspace paths;
- network destinations;
- databases/resources;
- secret references;
- maximum side-effect class;
- approval mode;
- duration;
- run/task/agent scope.

No wildcard host authority in v1.

## 4. Policy preflight

Preflight evaluates:

- actor identity;
- agent effective grants;
- parent and workspace ceilings;
- input trust/taint;
- requested paths;
- requested network destinations;
- required secrets;
- side effects;
- cost/resource budget;
- idempotency/retry;
- current approvals;
- schedule/automation mode.

Result:

- allow;
- allow with reduced scope;
- interrupt for approval;
- deny.

## 5. Taint and untrusted content

Content from external documents, web pages, repositories, tool outputs, or other non-operator sources is untrusted influence.

The broker must carry:

- content provenance;
- trust class;
- instruction authority;
- taint flags;
- affected turn/run scope.

Untrusted influence cannot silently authorize:

- new external writes;
- secret access;
- broad network egress;
- destructive actions;
- capability expansion.

## 6. Execution Envelope

The broker signs or authenticates an immutable envelope containing:

- execution job ID;
- tool ID/version;
- validated arguments;
- actor IDs;
- correlation/causation;
- workspace mount specification;
- sandbox profile;
- resource limits;
- network rules;
- filesystem rules;
- temporary secret references;
- deadline and TTL;
- retry/idempotency key;
- output limits;
- artifact capture rules;
- policy decision reference.

The executor rejects expired, malformed, replayed, or unauthorized envelopes.

## 7. Execution Manager

The executor is a separate process/service with controlled access to rootless Podman.

It must:

- maintain worker inventory;
- create ephemeral containers;
- use pinned image digests;
- run non-root;
- use read-only root filesystem where possible;
- mount only requested paths;
- deny network by default;
- enforce CPU/RAM/PID/disk/time limits;
- avoid privileged mode and host PID/network;
- never mount the Podman/Docker socket inside agent sandboxes;
- inject secrets into tmpfs/files or environment only for the process lifetime;
- stream logs;
- terminate process trees;
- collect output and cleanup.

## 8. Sandbox profiles

Initial profiles:

### `read-only-analysis`
- workspace read-only
- no network
- no secrets
- low resources

### `workspace-development`
- isolated worktree read/write
- no network by default
- compilers/build tools
- medium resources

### `network-research`
- read-only workspace
- allowlisted outbound HTTPS
- browser/search tools
- no high-value secrets

### `integration-test`
- isolated worktree
- optional service containers
- allowlisted registries
- controlled network

### `trusted-maintenance`
- operator-only
- narrow host maintenance tools
- always approval gated

## 9. Workspace concurrency

Each writing agent receives:

- isolated git worktree or overlay;
- branch;
- path scope;
- task lease.

Integration is owned by one agent/operator.

The system must:

- detect overlapping edits;
- preserve patches;
- show diffs;
- prevent silent writes to another agent's worktree;
- require explicit merge/promotion.

## 10. Result Envelope

Return:

- status;
- exit/finish reason;
- structured value;
- stdout/stderr/progress references;
- started/ended;
- resource usage;
- changed files;
- Git diff/patch;
- generated artifacts;
- content hashes;
- warnings;
- taint/trust classification;
- sandbox/tool/image versions;
- provenance/event references.

Large outputs are stored as artifacts, not injected directly into model context.

## 11. Implemented tool catalog

The release catalog has 188 unique manifests: 93 harness-owned native tools and 95 built-in,
connection-backed integration tools. The Tools view exposes readiness, schema, authority,
health, provenance, grants, connection requirements, and invocation history for every entry.
Catalog presence never implies that credentials, a route, or a sandbox are ready.

The selectable packs cover:

- **Core workspace:** rooted list/read/write/stat/search/unified-patch/mkdir/move/copy/trash,
  isolated-to-shared promotion, and bounded archive inspect/create/extract;
- **Git and code:** diff/status/log/show/blame/branches/stage/commit, code search/symbols/
  references/diagnostics, test discovery and sandboxed test execution;
- **Research and web:** governed search/fetch/browser extraction, evidence and citation
  capture, scholarly references, SEC filings/facts, economics, markets, public datasets,
  weather, maps, and travel availability;
- **Artifacts and widgets:** list/read/create/update/compare/export, interactive widget
  creation/update, and operator-interaction state visible to the agent;
- **Memory and context:** search/list/create/update/delete, accepted-memory context inspection,
  context search, and explicit source addition;
- **Orchestration:** agent catalog/inspect/spawn/message/wait/cancel, task list/manage (including
  delete through the canonical tombstone path), run/team/execution inspection, and schedule
  inspect/manage;
- **Data:** CSV/TSV and bounded OOXML spreadsheet query/transform/edit, structured data
  profile/query/transform, chart rendering, corpus indexing/search, and experiment comparison;
- **Business and personal integrations:** cloud files, mail, calendars, contacts, messaging,
  notes, tasks, projects, CRM, forms, repositories, accounting, commerce, meetings, invoices,
  CMS, social publishing, and e-signature through reviewed provider routes;
- **Media:** document extraction/comparison/composition plus sandboxed OCR, media inspection/
  transformation, and video frame extraction; and
- **Operations:** secrets references/leases, database query/mutation, health, logs, metrics,
  traces, deployment, notifications, webhooks, workflows, containers, notebooks, and bounded
  process controls.

In the standard API profile, 75 native tools are enabled. Ten agent-facing tools (`shell.exec`, `test.run`,
`notebook.execute`, the three `container.*` tools, `document.ocr`, `media.inspect`,
`media.transform`, and `video.frames`) are translated to fixed structured commands and are
enabled only with the validated rootless Podman worker. Seven `process.*`/quality/experiment
developer tools require `PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION=true`, remain outside default
agent grants, and carry host-control authority. The broker-only `hook.execute` adapter and
unavailable agent-to-primary `workspace.promote` capability are also disabled in the ordinary
agent catalog. Integration tools require an enabled reviewed
connection, exact provider-operation scopes, agent connection/scope grants, configured
write-only credentials, and healthy routing.

`workspace.promote` is retained as a typed but unavailable catalog capability. An agent cannot
copy or overwrite any file in the authoritative primary Git worktree, including ordinary
tracked content, `.git` metadata, refs, or configuration. Agent publication instead uses its
linked-worktree commit followed by governed exact-commit integration, verification, and
operator/integration-owner promotion. Operator uploads remain a separate 100 MiB streamed API
surface. Text reads/writes use stable no-follow descriptors and atomic installation; `.git` is
reserved from every agent-facing path, and archive and sandbox tools enforce bounded paths,
members, bytes, time, and output.

The operator Git status/diff API and native Git tools share the same repository validator and
hardened process configuration. The API does not accept argv or a Git subcommand: it exposes only
fixed read projections, executes with optional locks disabled, and applies independent timeout,
stderr, status-entry, and diff-byte ceilings. A non-repository is represented explicitly; a
repository containing command-capable config/attributes or linked control metadata is denied.

`agent.spawn` creates real least-authority leaf instances on root execute turns. Same-round
children run within `max_parallel_children`, and their durable results become tool messages
before supervisor synthesis. `task.manage` operates on the same canonical task board as the
UI. Interactive artifact state and accepted memory/context are exposed through explicit,
content-only read tools.

Mode attenuation is explicit: discuss exposes no tools; plan/review expose only granted
read-only tools; execute may expose granted write tools. `agent.spawn` is root-only and is
never exposed to an addressed child. Delegated children cannot spawn again and receive only
the tools explicitly requested and present in every effective grant ceiling. The current
delegated-child execution slice permits no network access and at most workspace writes. An
unexpected approval-required child call fails explicitly and is not resumable; the operator
must retry from a new turn.

External writes are durably approval-gated and reauthorized against the current manifest,
connection, agent definition, and effective grant when resumed. The invocation owns a lease
and idempotency boundary. Once a write may have started, failure or lease expiry records an
`indeterminate` terminal state and never automatically repeats it. Continuation dispatch is
leased and content-only, but the system does not claim strict exactly-once behavior across
third-party effects and runtime event commits.

## 12. MCP Manager

Responsibilities:

- server configuration;
- startup/shutdown;
- connection pooling;
- health checks;
- capability discovery;
- schema cache;
- credential scopes;
- tool-version snapshot;
- error normalization;
- server output taint.

MCP tools still pass through the broker.

The implementation uses the official MCP client for protocol negotiation, session IDs,
Streamable HTTP/SSE, discovery, and calls. Discovery is not authority: an empty allowlist
publishes no tools, and every published tool is namespaced, explicitly allowed, assigned an
independent read/write/delete classification, and still evaluated by the broker. HTTP MCP
connections use operator-owned host and port allowlists, DNS-answer/connected-peer checks,
redirect denial, bounded responses, and encrypted connection credentials.

Stdio is default-deny. `PUNTY_MCP_STDIO_EXECUTABLES` is an OS-path-separator-delimited
allowlist of exact absolute executable paths. Approved programs run without a shell, with a
sanitized environment and an empty temporary working directory. This is a host-trust boundary,
not a container sandbox: approving an executable authorizes that code to run as the harness OS
user. Changing the executable or arguments requires a new exact server version pin, discovery,
classification, and allowlist decision.

Connection secrets are AES-256-GCM ciphertext bound to the connection ID and field name. The
API exposes only declared/configured field names. `PUNTY_TOOL_SECRET_KEY` is a URL-safe base64
encoding of 32 bytes; when absent, a mode-0600 key is generated under the data directory.
Replacing that key makes existing ciphertext undecryptable because online rotation is not yet
implemented. Public connection config rejects credential-like keys, authentication headers,
URL userinfo, and undeclared secret references.

Remote descriptions and schemas are treated as untrusted data: secret echoes are rejected,
descriptions/annotations are sanitized before model exposure, remote JSON Schema references
and unsafe regular-expression features are refused, and discovered write/delete tools cannot
default to read authority. Changing a pinned server version clears classification and disables
its published package until rediscovery.

## 13. Security tests

Required:

- path traversal;
- symlink escape;
- workspace mount escape;
- command injection at adapter boundary;
- network denial;
- DNS/IP allowlist bypass;
- secret leakage;
- container socket access;
- privileged flag rejection;
- process-tree termination;
- replayed envelope rejection;
- expired envelope rejection;
- capability escalation by child agent;
- untrusted content requesting external write;
- cancellation and cleanup;
- resource exhaustion.
