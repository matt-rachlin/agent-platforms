import {
  INTERACTIVE_SESSION_PROTOCOL,
  PROJECTION_KEYS,
  type AgentSummary,
  type InteractiveSessionLimits,
  type InteractiveSessionSummary,
  type ConversationSummary,
  type GitWorkspacesProjection,
  type HookInvocationSummary,
  type HookExecutionResultDetail,
  type HookManifestDocument,
  type HookRecordDetail,
  type HookSummary,
  type HooksProjection,
  type ModelSummary,
  type ProcessSummary,
  type RepositorySummary,
  type RunSummary,
  type ServiceCatalog,
  type SkillSummary,
  type SkillCatalogDetail,
  type SkillManifestDocument,
  type SkillsProjection,
  type TaskSummary,
  type TelemetryProjection,
  type TranscriptEntry,
  type TranscriptProjection,
  type WorkspaceSummary,
  type WorkspaceTreeProjection,
  type WorkspaceTreeEntry,
} from "@punty/app-contracts";
import { InMemoryProjectionStore } from "@punty/projection-store";

export type WorkbenchScenarioName =
  | "default"
  | "skills"
  | "hooks"
  | "palette"
  | "long"
  | "empty"
  | "stale"
  | "approval"
  | "git-conflict"
  | "delegated"
  | "disabled-provider"
  | "skill-editor"
  | "hook-editor";

export interface WorkbenchFixtureOptions {
  readonly agentCount?: 8 | 20 | 100;
  readonly scenario?: WorkbenchScenarioName;
}

export interface WorkbenchFixture {
  readonly store: InMemoryProjectionStore;
  readonly services: ServiceCatalog;
  readonly workspaceId: string;
  readonly runId: string;
  readonly scenario: WorkbenchScenarioName;
  /**
   * Rebinds the workspace-scoped fixture projections. The fixture host wires
   * this to the `workspace.select` command so the switcher is exercised — and
   * provably not inert — outside the live control plane too.
   */
  readonly selectWorkspace: (workspaceId: string) => string | undefined;
  /** Republishes the workspace-scoped fixture projections in place. */
  readonly reloadWorkspace: () => void;
}

const WORKSPACE_ID = "workspace-punty";
const SECOND_WORKSPACE_ID = "workspace-verification-sandbox";
const RUN_ID = "run-r0421";
/** The fixture run's authoritative route, shaped exactly like `RunView`. */
const RUN_MODEL_PROFILE = "logical/reasoning-large";
const RUN_MODEL_SELECTION = "ollama:qwen3:8b";

/**
 * Two enabled, healthy routes with the profile and native-reasoning facts the
 * live `/api/v1/models` publishes. `ollama_think` exposes only the native
 * boolean pair, which is what makes "offer exactly what the route advertises"
 * observable offline.
 */
function createModelCatalog(enabled: boolean): readonly ModelSummary[] {
  return Object.freeze([
    Object.freeze({
      id: RUN_MODEL_SELECTION,
      provider: "ollama",
      model: "qwen3:8b",
      displayName: "qwen3:8b",
      enabled,
      healthy: true,
      profiles: Object.freeze(["logical/coding-large", "logical/general", "logical/local-private", "logical/reasoning-large", "logical/reasoning-medium"]),
      capabilities: Object.freeze(["reasoning", "structured_output", "tools"]),
      reasoningControl: "ollama_think",
      reasoningEfforts: Object.freeze(["none", "enabled"] as const),
    }),
    Object.freeze({
      id: "ollama-cloud:qwen3.5:397b",
      provider: "ollama-cloud",
      model: "qwen3.5:397b",
      displayName: "qwen3.5:397b",
      enabled,
      healthy: true,
      profiles: Object.freeze(["logical/coding-large", "logical/general", "logical/reasoning-large"]),
      capabilities: Object.freeze(["structured_output", "tools"]),
      reasoningEfforts: Object.freeze([]),
    }),
  ]);
}

function fixtureRuns(state: "running" | "waiting"): readonly RunSummary[] {
  return Object.freeze([Object.freeze({ id: RUN_ID, workspaceId: WORKSPACE_ID, state, startedAt: "2026-08-10T10:22:00Z", modelProfile: RUN_MODEL_PROFILE, modelSelection: RUN_MODEL_SELECTION })]);
}

/**
 * A second authoritative workspace, deliberately without Git activation: the
 * live control plane has legacy workspaces in exactly that state, and a turn in
 * one of them cannot create an agent.
 */
const FIXTURE_WORKSPACES: readonly WorkspaceSummary[] = Object.freeze([
  Object.freeze({ id: WORKSPACE_ID, name: "punty", trust: "trusted" as const, activeRunIds: Object.freeze([RUN_ID]), gitActivationConfirmed: true }),
  Object.freeze({ id: SECOND_WORKSPACE_ID, name: "verification-sandbox", trust: "trusted" as const, activeRunIds: Object.freeze([]), gitActivationConfirmed: false }),
]);

export function createWorkbenchFixture(options: WorkbenchFixtureOptions = {}): WorkbenchFixture {
  const scenario = options.scenario ?? "default";
  const agentCount = options.agentCount ?? 8;
  const store = new InMemoryProjectionStore();
  const agents = createAgents(agentCount);
  const skills = createSkills();
  const hooks = createHooks();
  const hookInvocations = createHookInvocations();
  const tasks = createTasks(scenario === "long");
  const processes = createProcesses(scenario === "long" ? 18 : 4);
  const transcript = createTranscript(scenario);
  const repositories = createRepositories(scenario === "git-conflict");
  const observedAt = "2026-08-10T10:31:00Z";
  const health = scenario === "stale" ? "stale" as const : "ready" as const;
  const problem = scenario === "stale" ? Object.freeze({ code: "events.disconnected", message: "Live updates are reconnecting; showing the last confirmed snapshot.", retryable: true, observedAt }) : undefined;
  const publish = <T>(key: string, data: T) => store.publish({ key, data, health, updatedAt: observedAt, ...(problem === undefined ? {} : { problem }) });

  publish(PROJECTION_KEYS.workspaces, FIXTURE_WORKSPACES);
  publish(PROJECTION_KEYS.runs, fixtureRuns(scenario === "approval" ? "waiting" : "running"));
  publish(PROJECTION_KEYS.tasks, tasks);
  publish(PROJECTION_KEYS.agents, agents);
  publish<SkillsProjection>(PROJECTION_KEYS.skills, { skills, resolvedCommands: resolvedSkillCommands(skills) });
  publish<HooksProjection>(PROJECTION_KEYS.hooks, { hooks, recentInvocations: hookInvocations });
  publish<GitWorkspacesProjection>(PROJECTION_KEYS.gitWorkspaces, { repositories });
  publish(PROJECTION_KEYS.processes, processes);
  publish<readonly ModelSummary[]>(PROJECTION_KEYS.models, createModelCatalog(scenario !== "disabled-provider"));
  publish(PROJECTION_KEYS.tools, [
    { id: "shell", displayName: "Shell / Process", enabled: true, requiredCapabilities: ["process.spawn"] },
    { id: "filesystem", displayName: "Filesystem", enabled: true, requiredCapabilities: ["workspace.read", "workspace.write"] },
    { id: "git", displayName: "Git", enabled: true, requiredCapabilities: ["git.status", "git.diff"] },
    { id: "browser", displayName: "Browser / Search", enabled: false, requiredCapabilities: ["network.external"] },
  ]);
  publish<TranscriptProjection>(PROJECTION_KEYS.transcript, transcript);
  publish(PROJECTION_KEYS.approvals, scenario === "approval" ? [{ id: "approval-42", workspaceId: WORKSPACE_ID, runId: RUN_ID, state: "pending", kind: "filesystem.write", title: "Write generated migration", summary: "Sentry requests one-time permission to update the versioned layout fixture.", createdAt: observedAt }] : []);
  publish<WorkspaceTreeProjection>(PROJECTION_KEYS.workspaceTree, createWorkspaceTree(scenario === "long"));
  publish<readonly ConversationSummary[]>(PROJECTION_KEYS.conversations, createConversations());
  publish<TelemetryProjection>(PROJECTION_KEYS.telemetry, { fiveHourPercent: 68, weeklyPercent: 83, contextTokens: 54_000, activity: "Primary agent is planning" });

  const services = createFixtureServices({ store, agents, hooks, hookInvocations, skills, tasks, processes, repositories });
  const bindWorkspace = (workspaceId: string): string | undefined => {
    const primary = workspaceId === WORKSPACE_ID;
    store.publish({ key: PROJECTION_KEYS.runs, data: primary ? fixtureRuns(scenario === "approval" ? "waiting" : "running") : [], health: "ready", updatedAt: observedAt });
    store.publish({ key: PROJECTION_KEYS.conversations, data: primary ? createConversations() : [], health: "ready", updatedAt: observedAt });
    store.publish({ key: PROJECTION_KEYS.workspaceTree, data: primary ? createWorkspaceTree(scenario === "long") : Object.freeze({ workspaceId, entries: Object.freeze([]) }), health: "ready", updatedAt: observedAt });
    store.publish({ key: PROJECTION_KEYS.gitWorkspaces, data: Object.freeze({ repositories: primary ? repositories : Object.freeze([]) }), health: "ready", updatedAt: observedAt });
    return primary ? RUN_ID : undefined;
  };
  return Object.freeze({
    store,
    services,
    workspaceId: WORKSPACE_ID,
    runId: RUN_ID,
    scenario,
    selectWorkspace: bindWorkspace,
    reloadWorkspace: () => { bindWorkspace(store.read<WorkspaceTreeProjection>(PROJECTION_KEYS.workspaceTree)?.data?.workspaceId ?? WORKSPACE_ID); },
  });
}

export function createUnavailableProjectionStore(reason: string): InMemoryProjectionStore {
  const store = new InMemoryProjectionStore();
  const problem = Object.freeze({ code: "backend.unavailable", message: reason, retryable: true, observedAt: new Date().toISOString() });
  for (const key of Object.values(PROJECTION_KEYS)) store.setHealth(key, "unavailable", problem);
  return store;
}

function createTasks(longNames: boolean): readonly TaskSummary[] {
  const values: readonly [string, TaskSummary["state"], string?][] = [
    ["Map workspace architecture", "completed", "agent-atlas"],
    ["Build Skills and Hooks foundations", "running", "agent-forge"],
    ["Audit Git workspace isolation", "ready", "agent-sentry"],
    ["Validate widget replacement seams", "blocked", "agent-delta"],
    ["Package Electron shell", "pending", "agent-quill"],
    ["Wire canonical event reconnect", "running", "agent-relay"],
    ["Harden artifact sandbox", "review", "agent-mosaic"],
    ["Validate Skills, Hooks and Git promotion", "ready", "agent-lens"],
  ];
  return Object.freeze(values.map(([title, state, assigneeId], index) => Object.freeze({
    id: `task-${index + 1}`,
    runId: RUN_ID,
    title: longNames ? `${title} — preserve a deliberately long, descriptive task name without collapsing state or ownership` : title,
    state,
    ...(assigneeId === undefined ? {} : { assigneeId }),
    revision: index + 1,
  })));
}

const agentNames = ["Atlas", "Forge", "Sentry", "Quill", "Lens", "Delta", "Relay", "Mosaic"] as const;
const agentRoles = ["Workspace map", "Registry build", "Sandbox review", "Docs + notes", "Event trace", "Integration test", "Reconnect logic", "Artifact security"] as const;
const workerColors = ["#6f7cff", "#35c6b0", "#e8b84b", "#ee6d61", "#aa7cf4", "#4fa7f7", "#78c86e", "#d86aa6"] as const;

function createAgents(count: number): readonly AgentSummary[] {
  return Object.freeze(Array.from({ length: count }, (_, index) => {
    const base = index % agentNames.length;
    return Object.freeze({
      id: `agent-${index + 1}`,
      runId: RUN_ID,
      name: index < agentNames.length ? agentNames[base]! : `Worker ${String(index + 1).padStart(3, "0")}`,
      role: index < agentRoles.length ? agentRoles[base]! : `Delegated shard ${index + 1}`,
      state: index % 11 === 5 ? "failed" as const : index % 4 === 2 ? "waiting" as const : "active" as const,
      ...(index === 0 ? {} : { parentAgentId: "agent-primary" }),
      workerColor: workerColors[base]!,
    });
  }));
}

function createSkills(): readonly SkillSummary[] {
  const rows: readonly Omit<SkillSummary, "enabled" | "eligible" | "requiredCapabilities" | "revision">[] = [
    { id: "skill-system-review", version: "2.3.1", command: "/review", aliases: ["/audit"], title: "Review workspace", description: "Ask a delegated reviewer to inspect the current change and return evidence.", scope: "system", status: "enabled", executionMode: "delegate", provenance: { source: "platform", signer: "punty" }, contentHash: "8b1a9953", collision: true },
    { id: "skill-workspace-review", version: "1.1.0", command: "/review", aliases: [], title: "Workspace review policy", description: "Run the trusted workspace-specific review workflow before integration.", scope: "workspace", status: "enabled", executionMode: "workflow", provenance: { source: ".punty/skills", trust: "workspace" }, contentHash: "e1671797", collision: true },
    { id: "skill-test", version: "3.0.0", command: "/test", aliases: ["/verify"], title: "Run focused tests", description: "Execute the registered verification plan with bounded tools and time.", scope: "system", status: "enabled", executionMode: "inline", provenance: { source: "platform", signer: "punty" }, contentHash: "b78f5766", collision: false },
    { id: "skill-release", version: "1.4.2", command: "/release", aliases: [], title: "Prepare integration release", description: "Verify evidence and stage an integration-owner handoff.", scope: "user", status: "enabled", executionMode: "workflow", provenance: { source: "operator", owner: "user_local" }, contentHash: "c90a13d8", collision: false },
    { id: "skill-docs", version: "0.9.0", command: "/docs", aliases: [], title: "Documentation sweep", description: "Update the implementation notes without widening filesystem authority.", scope: "workspace", status: "disabled", executionMode: "inline", provenance: { source: ".punty/skills", trust: "workspace" }, contentHash: "45c48cce", collision: false, unavailableReason: "Disabled by workspace policy" },
  ];
  return Object.freeze(rows.map((row, index) => Object.freeze({ ...row, revision: index + 1, enabled: row.status === "enabled", eligible: row.status === "enabled" && row.unavailableReason === undefined, requiredCapabilities: Object.freeze(row.executionMode === "delegate" ? ["agents.delegate"] : ["workspace.read"]) })));
}

function createHooks(): readonly HookSummary[] {
  const rows = [
    ["hook-trust", "Workspace trust gate", "workspace.before_trust", "validator", "system", "fail_closed", "builtin", 4000, 10, "platform", "core-trusted"],
    ["hook-command", "Command policy", "command.before_validate", "transformer", "system", "fail_closed", "builtin", 1500, 20, "platform", "core-trusted"],
    ["hook-tool", "Tool authorization audit", "tool.before_authorize", "observer", "workspace", "fail_open", "sandboxed", 2000, 40, "workspace", "workspace-trusted"],
    ["hook-process", "Process spawn approval", "process.before_spawn", "validator", "workspace", "approval", "sandboxed", 5000, 50, "workspace", "workspace-trusted"],
    ["hook-git", "Git integration verifier", "git.before_integrate", "wrapper", "user", "fail_closed", "service", 12000, 60, "operator", "service-reviewed"],
    ["hook-event", "Canonical event observer", "event.after_append", "observer", "system", "fail_open", "builtin", 500, 1000, "platform", "core-trusted"],
  ] as const;
  return Object.freeze(rows.map(([id, title, lifecyclePoint, kind, scope, failurePolicy, executionMode, timeoutMs, order, orderingClass, trust], index) => Object.freeze({
    id,
    version: `1.${index}.0`,
    title,
    lifecyclePoint,
    kind,
    scope,
    status: "enabled" as const,
    enabled: true,
    order,
    orderingClass,
    trust,
    failurePolicy,
    executionMode,
    timeoutMs,
    revision: index + 1,
    provenance: Object.freeze({ source: orderingClass, reviewed: true }),
  })));
}

function createHookInvocations(): readonly HookInvocationSummary[] {
  return Object.freeze([
    Object.freeze({ id: "hookinv-1", hookId: "hook-tool", hookVersionId: "hookver-tool-3", workspaceId: WORKSPACE_ID, runId: RUN_ID, lifecyclePoint: "tool.before_authorize", status: "succeeded" as const, createdAt: "2026-08-10T10:29:00Z", updatedAt: "2026-08-10T10:29:01Z", finishedAt: "2026-08-10T10:29:01Z", decision: "continue", recursionDepth: 0, correlationId: "corr-hook-tool-1" }),
    Object.freeze({ id: "hookinv-2", hookId: "hook-process", hookVersionId: "hookver-process-4", workspaceId: WORKSPACE_ID, runId: RUN_ID, lifecyclePoint: "process.before_spawn", status: "approval-required" as const, createdAt: "2026-08-10T10:30:00Z", updatedAt: "2026-08-10T10:30:01Z", decision: "approval_required", approvalId: "approval-42", recursionDepth: 0, correlationId: "corr-hook-process-2" }),
  ]);
}

/**
 * Interactive managed shells as the live projection publishes them: a sandbox
 * session has a container rather than a host pid, and a finished one carries the
 * control plane's own terminal reason.
 */
function createProcesses(count: number): readonly ProcessSummary[] {
  const shells = ["bash", "sh"];
  return Object.freeze(Array.from({ length: count }, (_, index) => {
    const state = index % 4 === 3 ? "exited" as const : index % 7 === 2 ? "failed" as const : "running" as const;
    return Object.freeze({
      id: `ptysession-${index + 1}`,
      runId: RUN_ID,
      agentId: `agent-${(index % 8) + 1}`,
      kind: "shell" as const,
      state,
      startedAt: `2026-08-10T10:${String(17 + (index % 12)).padStart(2, "0")}:00Z`,
      ...(state === "exited" ? { exitCode: 0, reason: "operator_closed" } : {}),
      ...(state === "failed" ? { exitCode: 1, reason: "output_limit_exceeded" } : {}),
      command: `${shells[index % shells.length]!} · read-write · ${88 + index}×${24 + (index % 6)}`,
      sandboxId: `ah-pty-${91 + index}`,
    });
  }));
}

const FIXTURE_SESSION_LIMITS: InteractiveSessionLimits = Object.freeze({
  maxSessions: 4,
  maxSessionsPerWorkspace: 2,
  idleTimeoutSeconds: 900,
  maxSessionSeconds: 3600,
  maxOutputBytes: 8 * 1024 * 1024,
  maxInputBytes: 1024 * 1024,
  maxInputFrameBytes: 4096,
  maxCols: 500,
  maxRows: 200,
  shells: Object.freeze(["bash", "sh"]),
  protocol: INTERACTIVE_SESSION_PROTOCOL,
});

function fixtureInteractiveSession(process: ProcessSummary): InteractiveSessionSummary {
  return Object.freeze({
    sessionId: process.id,
    executionId: `exec-${process.id}`,
    workspaceId: WORKSPACE_ID,
    ...(process.runId === undefined ? {} : { runId: process.runId }),
    ...(process.agentId === undefined ? {} : { agentInstanceId: process.agentId }),
    container: process.sandboxId ?? `sbox-${process.id}`,
    image: "localhost/punty-worker:fixture",
    shell: "bash",
    access: "read_write" as const,
    cols: 80,
    rows: 24,
    state: process.state === "running" ? "running" as const : "closed" as const,
    ...(process.state === "running" ? {} : { reason: process.state === "failed" ? "output_limit_exceeded" : "exited" }),
    ...(process.exitCode === undefined ? {} : { exitCode: process.exitCode }),
    bytesIn: 0,
    bytesOut: 0,
    outputFrames: 0,
    resizes: 0,
    openedAt: process.startedAt,
  });
}

function createTranscript(scenario: WorkbenchScenarioName): TranscriptProjection {
  if (scenario === "empty") return Object.freeze({ entries: Object.freeze([]), scope: "primary" });
  const base: TranscriptEntry[] = [
    { id: "message-1", kind: "text.user", author: "You", role: "user", occurredAt: "10:22:31", data: "Build the workspace browser first, then have a second agent review the Git and path-safety behavior. Keep the implementation isolated from control-plane state.", tags: ["@primary", "mode: execute", "2 attachments"] },
    { id: "message-2", kind: "text.agent", author: "Primary Agent · Architect", role: "primary-agent", occurredAt: "10:22:39", data: "I split the work into implementation and review. Atlas owns the file-tree component and workspace API; Sentry owns the path and Git safety review.\n\nThe shared project remains read-only to the reviewer. The builder has a per-agent worktree and no network access." },
    { id: "message-3", kind: "text.system", author: "System event", role: "system", occurredAt: "10:22:42", data: "Dynamic team instantiated: Primary Agent → Atlas (implementation), Sentry (security review), Quill (integration).", tags: ["team-18", "3 children", "budget $4.00"] },
    { id: "message-4", kind: "text.agent", author: "Delegated Agent · Atlas", role: "delegated-agent", agentId: "agent-1", occurredAt: "10:25:18", data: "The embedded explorer now supports nested folders, selected-file state, Git decorations, branch metadata, and workspace-scoped search." },
    { id: "message-5", kind: "tool.result", author: "Tool · workspace.status", role: "tool", occurredAt: "10:25:31", data: { title: "Workspace changes", files: 18, tests: 42, coverage: "84%" } },
  ];
  if (scenario === "approval") base.splice(1, 0, { id: "message-approval", kind: "approval", author: "Approval required", role: "system", occurredAt: "10:30:12", data: { title: "Approve /generate-migration", summary: "Grant one immutable Skill version bounded workspace-write authority.", approvalId: "approval-42", consentReady: true, producer: "skill_platform", approvalKind: "skill_invocation", action: "skill.invoke", resource: "skill_version:skillver-generate-migration-3", resourceType: "skill_version", resourceId: "skillver-generate-migration-3", resourceName: "/generate-migration", resourceVersion: "3.0.0", resourceOperation: "skill.invoke", sideEffect: "workspace_write", authorityClass: "workspace_write", affectedTarget: "workspace_path:migrations/generated.sql", affectedTargetType: "workspace_path", affectedTargetId: "migrations/generated.sql", affectedTargetLabel: "Generated migration", affectedTargetOperation: "write", affectedTargetSelectorSha256: "c".repeat(64), authorityTools: "workspace.write", authorityMaxSideEffect: "workspace_write", authorityAllowNetwork: false, authorityReadableScopes: "workspace:.", authorityWritableScopes: "workspace:migrations", authorityConnectionRefs: "(none)", authorityNetworkScope: "none", resourceInvocationId: "skillinv-migration-42", argumentsSha256: "b".repeat(64), actorType: "agent", actorId: "agent-sentry", workspaceId: WORKSPACE_ID, requestedScope: "once", duration: "single_execution", requestSha256: "a".repeat(64), continuationKind: "skill", continuationId: "skillinv-migration-42", resumable: true } });
  if (scenario === "long") {
    for (let index = 0; index < 36; index++) base.push({ id: `message-long-${index}`, kind: "text.agent", author: `Delegated Agent · ${agentNames[index % agentNames.length]}`, role: "delegated-agent", agentId: `agent-${(index % 8) + 1}`, occurredAt: `10:${String(31 + Math.floor(index / 6)).padStart(2, "0")}:${String(index % 60).padStart(2, "0")}`, data: `Verification shard ${index + 1} completed a bounded inspection and attached evidence without mutating the protected operator worktree.` });
  }
  return Object.freeze({ entries: Object.freeze(base.map((entry) => Object.freeze(entry))), scope: "primary" });
}

function createRepositories(conflicted: boolean): GitWorkspacesProjection["repositories"] {
  const worktrees: RepositorySummary["worktrees"] = Object.freeze([
    { id: "worktree-main", repositoryId: "repo-punty", branch: "main", baseCommit: "f331a92", headCommit: "f331a92", state: "locked", workingTree: "clean", purpose: "main", writable: false, privateRemote: "healthy" },
    { id: "worktree-atlas", repositoryId: "repo-punty", agentId: "agent-1", branch: "ah/run-42/atlas", baseCommit: "f331a92", headCommit: "d8ca211", state: "active", workingTree: "clean", purpose: "agent", writable: true, privateRemote: "healthy" },
    { id: "worktree-forge", repositoryId: "repo-punty", agentId: "agent-2", branch: "ah/run-42/forge", baseCommit: "f331a92", headCommit: "71c3fe0", state: conflicted ? "blocked" : "active", workingTree: conflicted ? "conflicted" : "dirty", purpose: "agent", writable: true, privateRemote: "healthy" },
    { id: "worktree-integration", repositoryId: "repo-punty", branch: "ah/integration/electron-evolution", baseCommit: "f331a92", headCommit: "a5013e4", state: conflicted ? "blocked" : "active", workingTree: conflicted ? "conflicted" : "clean", purpose: "integration", writable: true, privateRemote: "healthy" },
  ]);
  const repository: RepositorySummary = { id: "repo-punty", workspaceId: WORKSPACE_ID, displayName: "punty", integrationBranch: "ah/integration/electron-evolution", mainWorktreeProtected: true, remoteName: "origin", remoteVisibility: "private", trust: "trusted", state: conflicted ? "conflicted" : "ready", worktrees };
  return Object.freeze([Object.freeze(repository)]);
}

function createWorkspaceTree(large: boolean): WorkspaceTreeProjection {
  const entries: WorkspaceTreeEntry[] = [
    { path: ".", name: "punty", kind: "directory" as const, depth: 0 },
    { path: "frontend", name: "frontend", kind: "directory" as const, depth: 1 },
    { path: "frontend/src", name: "src", kind: "directory" as const, depth: 2 },
    { path: "frontend/src/workspace_tree.tsx", name: "workspace_tree.tsx", kind: "file" as const, depth: 3, gitState: "modified" as const },
    { path: "frontend/src/workspace_api.ts", name: "workspace_api.ts", kind: "file" as const, depth: 3, gitState: "added" as const },
    { path: "frontend/src/git_status.ts", name: "git_status.ts", kind: "file" as const, depth: 3, gitState: "untracked" as const },
    { path: "backend", name: "backend", kind: "directory" as const, depth: 1 },
    { path: "docs", name: "docs", kind: "directory" as const, depth: 1 },
  ];
  if (large) for (let index = 0; index < 70; index++) entries.push({ path: `packages/widget-${index}/src/index.ts`, name: `widget-${index}.tsx`, kind: "file", depth: 2 });
  return Object.freeze({ workspaceId: WORKSPACE_ID, entries: Object.freeze(entries) });
}

function createConversations(): readonly ConversationSummary[] {
  return Object.freeze([
    { id: RUN_ID, title: "Workspace browser implementation", description: "File tree, Git state, dynamic team review and path safety.", state: "active", updatedAt: "10:22", agentCount: 8 },
    { id: "run-39", title: "Execution broker design", description: "Sandbox contracts, worker leases and result envelopes.", state: "complete", updatedAt: "Yesterday", agentCount: 3 },
    { id: "run-37", title: "Agent factory capability review", description: "Attenuation, ad hoc definitions and runtime lifecycle.", state: "complete", updatedAt: "Aug 9", agentCount: 3 },
    { id: "run-31", title: "Context and memory integration", description: "Knowledge boundaries and retrieval policy.", state: "complete", updatedAt: "Aug 8", agentCount: 2 },
  ]);
}

function resolvedSkillCommands(skills: readonly SkillSummary[]): Readonly<Record<string, string>> {
  return Object.freeze(Object.fromEntries(skills.filter((skill) => skill.eligible && !skill.collision).map((skill) => [skill.command, skill.id])));
}

function createFixtureServices(data: {
  readonly store: InMemoryProjectionStore;
  readonly agents: readonly AgentSummary[];
  readonly hooks: readonly HookSummary[];
  readonly hookInvocations: readonly HookInvocationSummary[];
  readonly skills: readonly SkillSummary[];
  readonly tasks: readonly TaskSummary[];
  readonly processes: readonly ProcessSummary[];
  readonly repositories: GitWorkspacesProjection["repositories"];
}): ServiceCatalog {
  const page = <T>(items: readonly T[]) => Promise.resolve(Object.freeze({ items }));
  const catalog: ServiceCatalog = {
    workspaces: {
      list: () => page(currentWorkspaces(data)),
      get: async (id) => requireById(currentWorkspaces(data), id),
      async setTrust(id, trust) {
        const current = requireById(currentWorkspaces(data), id);
        const next = Object.freeze({ ...current, trust, gitActivationConfirmed: trust === "trusted" });
        data.store.publish({ key: PROJECTION_KEYS.workspaces, data: currentWorkspaces(data).map((workspace) => workspace.id === id ? next : workspace), health: "ready" });
        return next;
      },
    },
    runs: {
      list: () => page(currentRuns(data)),
      get: async (id) => requireById(currentRuns(data), id),
      start: async () => requireById(currentRuns(data), RUN_ID),
      cancel: async () => undefined,
      /**
       * Mirrors the control plane's validation exactly, so the offline fixture
       * exercises the same refusals: an unknown or unserved profile, an exact
       * route in the profile field, and a pin that does not serve the profile
       * are all rejected instead of silently accepted.
       */
      async updateRoute(id, route) {
        const current = requireById(currentRuns(data), id);
        const catalog = currentModels(data).filter((model) => model.enabled && model.healthy);
        if (route.modelProfile.includes(":")) throw new Error(`Unknown or unavailable model profile: ${route.modelProfile}`);
        if (route.modelSelection !== undefined) {
          const selected = catalog.find((model) => model.id === route.modelSelection);
          if (selected === undefined) throw new Error(`Unknown or unavailable model: ${route.modelSelection}`);
          if (!selected.profiles.includes(route.modelProfile)) throw new Error(`Model ${route.modelSelection} does not support profile ${route.modelProfile}`);
        } else if (!catalog.some((model) => model.profiles.includes(route.modelProfile))) {
          throw new Error(`Unknown or unavailable model profile: ${route.modelProfile}`);
        }
        // Rebuilt rather than spread over `current`: an omitted `modelSelection`
        // means "route by profile", so the previous pin must not survive.
        const next: RunSummary = Object.freeze({
          id: current.id,
          workspaceId: current.workspaceId,
          state: current.state,
          ...(current.startedAt === undefined ? {} : { startedAt: current.startedAt }),
          ...(current.finishedAt === undefined ? {} : { finishedAt: current.finishedAt }),
          modelProfile: route.modelProfile,
          ...(route.modelSelection === undefined ? {} : { modelSelection: route.modelSelection }),
        });
        data.store.publish({ key: PROJECTION_KEYS.runs, data: currentRuns(data).map((run) => run.id === id ? next : run), health: "ready" });
        return next;
      },
    },
    tasks: { list: () => page(data.tasks), get: async (id) => requireById(data.tasks, id), update: async (id) => requireById(data.tasks, id) },
    agents: { list: () => page(data.agents), get: async (id) => requireById(data.agents, id), delegate: async () => data.agents[0]!, requestStop: async () => undefined },
    skills: {
      list: async () => data.skills,
      async get(skillId) { return skillDetail(requireById(currentSkills(data), skillId)); },
      async create(input) {
        const manifest = input.package.manifest;
        const next = skillSummaryFromManifest(manifest);
        publishSkills(data, [...currentSkills(data).filter((skill) => skill.id !== next.id), next]);
        return skillDetail(next);
      },
      async createVersion(skillId, input) {
        const current = requireById(currentSkills(data), skillId);
        const next = Object.freeze({ ...skillSummaryFromManifest(input.package.manifest), id: current.id, collision: current.collision, revision: current.revision + 1 });
        publishSkills(data, currentSkills(data).map((skill) => skill.id === skillId ? next : skill));
        return skillDetail(next);
      },
      async setStatus(skillId, status) {
        const current = requireById(currentSkills(data), skillId);
        const next = Object.freeze({ ...current, status, enabled: status === "enabled", eligible: status === "enabled", revision: current.revision + 1 });
        publishSkills(data, currentSkills(data).map((skill) => skill.id === skillId ? next : skill));
        return skillDetail(next).definition;
      },
      async test(skillId) {
        const skill = requireById(currentSkills(data), skillId);
        return Object.freeze({ id: `evaluation-${skill.id}`, skillVersionId: `skill-version-${skill.id}`, status: "passed" as const, result: Object.freeze({ checks: 3, passed: true }), evidenceRefs: Object.freeze(["fixture://skill-evaluation"]), createdAt: "2026-08-10T10:34:00Z" });
      },
      async delete(skillId) {
        const current = requireById(currentSkills(data), skillId);
        if (current.status !== "draft") return Object.freeze({ skillId, deleted: false, definition: skillDetail(current).definition });
        publishSkills(data, currentSkills(data).filter((skill) => skill.id !== skillId));
        return Object.freeze({ skillId, deleted: true });
      },
      async resolve(_workspaceId, commandText) {
        const command = commandText.trim().split(/\s+/, 1)[0] ?? "";
        const namespaced = /^\/skill:(system|user|workspace|run)\/(.+)$/.exec(command);
        const candidates = data.skills.filter((skill) => skill.eligible && (skill.command === (namespaced ? `/${namespaced[2]}` : command) || skill.aliases.includes(command as `/${string}`)) && (!namespaced || skill.scope === namespaced[1]));
        if (candidates.length === 1) return { kind: "resolved", skill: candidates[0]!, candidates };
        if (candidates.length > 1) return { kind: "ambiguous", candidates, reason: "Command collision: select a namespaced Skill." };
        const unavailable = data.skills.filter((skill) => skill.command === command && !skill.eligible);
        return unavailable.length > 0 ? { kind: "unavailable", candidates: unavailable, reason: unavailable[0]!.unavailableReason ?? "Skill unavailable" } : { kind: "not-found", candidates: [], reason: "No registered Skill matches this command." };
      },
      async invoke(_workspaceId, skillId) { const skill = requireById(data.skills, skillId); return { invocationId: `skill-invocation-${Date.now()}`, skillId: skill.id, skillVersion: skill.version, correlationId: `corr-${Date.now()}`, status: "accepted" }; },
    },
    hooks: {
      list: async () => data.hooks,
      async get(hookId) { return hookDetail(requireById(currentHooks(data), hookId)); },
      async create(_workspaceId, manifest) { const next = hookSummaryFromManifest(manifest); publishHooks(data, [...currentHooks(data).filter((hook) => hook.id !== next.id), next]); return hookDetail(next); },
      async createVersion(hookId, manifest) { const next = Object.freeze({ ...hookSummaryFromManifest(manifest), id: hookId, revision: requireById(currentHooks(data), hookId).revision + 1 }); publishHooks(data, currentHooks(data).map((hook) => hook.id === hookId ? next : hook)); return hookDetail(next); },
      async setEnabled(hookId, enabled) {
        const current = requireById(currentHooks(data), hookId);
        const next = Object.freeze({ ...current, enabled, status: enabled ? "enabled" as const : "disabled" as const, revision: current.revision + 1 });
        const projection = data.store.read<HooksProjection>(PROJECTION_KEYS.hooks)?.data;
        data.store.publish({ key: PROJECTION_KEYS.hooks, data: { hooks: (projection?.hooks ?? data.hooks).map((hook) => hook.id === hookId ? next : hook), recentInvocations: projection?.recentInvocations ?? [] }, health: "ready" });
        return next;
      },
      async deprecate(hookId) {
        const current = requireById(currentHooks(data), hookId);
        const next = Object.freeze({ ...current, enabled: false, status: "deprecated" as const, revision: current.revision + 1 });
        publishHooks(data, currentHooks(data).map((hook) => hook.id === hookId ? next : hook));
        return hookDetail(next);
      },
      reorder: async () => data.hooks,
      recentInvocations: () => page(data.hookInvocations),
      test: async () => fixtureHookResult(),
      simulate: async () => fixtureHookResult(),
    },
    gitWorkspaces: { getWorkspaceStatus: async () => ({ workspaceId: WORKSPACE_ID, repository: true, clean: false, branch: "ah/integration/electron-evolution", ahead: 3, behind: 0, conflictedPaths: [], changedPaths: ["frontend/src/workspace_tree.tsx"] }), listRepositories: async () => data.repositories, getWorktree: async (id) => requireById(data.repositories.flatMap((repository) => repository.worktrees), id), createAgentWorktree: async () => data.repositories[0]!.worktrees[1]!, integrate: async () => data.repositories[0]!.worktrees.at(-1)! },
    models: {
      list: async () => currentModels(data),
      setEnabled: async (id, enabled) => Object.freeze({ ...requireById(currentModels(data), id), enabled }),
    },
    tools: { list: async () => [{ id: "shell", displayName: "Shell / Process", enabled: true, requiredCapabilities: ["process.spawn"] }], setEnabled: async (id, enabled) => ({ id, displayName: id, enabled, requiredCapabilities: [] }) },
    processes: { list: async () => data.processes, requestStop: async () => undefined, requestKill: async () => undefined },
    /**
     * The offline fixture keeps the managed-shell inventory readable and its
     * close verb working, but states plainly that this host has no sandbox
     * backend behind it: the terminal then gates itself with that reason rather
     * than offering an Open button that could only fail.
     */
    interactiveSessions: {
      list: async () => Object.freeze({ sessions: Object.freeze(data.processes.map(fixtureInteractiveSession)), limits: FIXTURE_SESSION_LIMITS }),
      close: async () => undefined,
      health: async () => Object.freeze({
        available: false,
        blockers: Object.freeze(["fixture_host_has_no_sandbox_backend"]),
        activeSessions: data.processes.filter((process) => process.state === "running").length,
        contentPersisted: false,
        limits: FIXTURE_SESSION_LIMITS,
      }),
    },
    artifacts: { list: () => page([]), get: async () => { throw new Error("Fixture artifact content is isolated"); } },
    workspaceFiles: { list: async () => data.store.read<WorkspaceTreeProjection>(PROJECTION_KEYS.workspaceTree)?.data?.entries ?? [] },
    transcript: { snapshot: async () => [], workspaceSnapshot: async () => [], send: async () => ({ accepted: true, queuedAt: "2026-08-10T10:32:00Z" }) },
    approvals: { list: async () => [], decide: async (_id, decision) => ({ state: decision === "approve" ? "approved" : "denied" }) },
  };
  return Object.freeze(catalog);
}

function currentWorkspaces(data: { readonly store: InMemoryProjectionStore }): readonly WorkspaceSummary[] {
  return data.store.read<readonly WorkspaceSummary[]>(PROJECTION_KEYS.workspaces)?.data ?? FIXTURE_WORKSPACES;
}

function currentRuns(data: { readonly store: InMemoryProjectionStore }): readonly RunSummary[] {
  return data.store.read<readonly RunSummary[]>(PROJECTION_KEYS.runs)?.data ?? fixtureRuns("running");
}

function currentModels(data: { readonly store: InMemoryProjectionStore }): readonly ModelSummary[] {
  return data.store.read<readonly ModelSummary[]>(PROJECTION_KEYS.models)?.data ?? createModelCatalog(true);
}

function currentSkills(data: { readonly store: InMemoryProjectionStore; readonly skills: readonly SkillSummary[] }): readonly SkillSummary[] {
  return data.store.read<SkillsProjection>(PROJECTION_KEYS.skills)?.data?.skills ?? data.skills;
}

function publishSkills(data: { readonly store: InMemoryProjectionStore }, skills: readonly SkillSummary[]): void {
  data.store.publish({ key: PROJECTION_KEYS.skills, data: { skills: Object.freeze([...skills]), resolvedCommands: resolvedSkillCommands(skills) }, health: "ready" });
}

function skillSummaryFromManifest(manifest: SkillManifestDocument): SkillSummary {
  return Object.freeze({
    id: manifest.skill_id ?? `skill_${manifest.name.replaceAll("-", "_")}`,
    version: manifest.version,
    revision: 1,
    command: `/${manifest.command}`,
    title: manifest.title,
    description: manifest.description,
    aliases: Object.freeze((manifest.aliases ?? []).map((alias) => `/${alias}` as `/${string}`)),
    scope: manifest.scope,
    status: manifest.status,
    executionMode: manifest.execution.mode,
    provenance: manifest.provenance,
    contentHash: `fixture-${manifest.version}`,
    collision: false,
    enabled: manifest.status === "enabled",
    eligible: manifest.status === "enabled",
    requiredCapabilities: Object.freeze([...manifest.capability_policy.required]),
  });
}

function skillDetail(skill: SkillSummary): SkillCatalogDetail {
  const manifest: SkillManifestDocument = {
    schema_version: 1,
    skill_id: skill.id,
    name: skill.command.slice(1).replace(/[^a-z0-9-]/g, "-") || "skill",
    title: skill.title,
    description: skill.description,
    version: skill.version,
    command: skill.command.slice(1),
    aliases: skill.aliases.map((alias) => alias.slice(1)),
    namespace: skill.scope,
    scope: skill.scope,
    owner: "user_local",
    status: skill.status,
    execution: skill.executionMode === "delegate" ? { mode: "delegate", agent_profile_ref: "reviewer" } : skill.executionMode === "workflow" ? { mode: "workflow", workflow_ref: "workflow://fixture" } : { mode: "inline" },
    instructions: { entrypoint: "instructions.md" },
    capability_policy: { required: skill.requiredCapabilities },
    arguments_schema: { type: "object" },
    result_schema: { type: "object" },
    provenance: skill.provenance,
  };
  return Object.freeze({
    definition: Object.freeze({ id: skill.id, name: manifest.name, title: skill.title, description: skill.description, scope: skill.scope, workspaceId: WORKSPACE_ID, owner: manifest.owner, status: skill.status, revision: skill.revision, createdAt: "2026-08-10T10:00:00Z", updatedAt: "2026-08-10T10:31:00Z" }),
    version: Object.freeze({ id: `skill-version-${skill.id}`, skillId: skill.id, semanticVersion: skill.version, command: skill.command, aliases: skill.aliases, executionMode: skill.executionMode, manifest, compiled: Object.freeze({ instructionText: "Fixture instructions", modules: Object.freeze({}), fileHashes: Object.freeze({ "instructions.md": "fixture" }), contentHash: skill.contentHash ?? "fixture" }), contentHash: skill.contentHash ?? "fixture", provenance: skill.provenance, createdAt: "2026-08-10T10:31:00Z" }),
  });
}

function currentHooks(data: { readonly store: InMemoryProjectionStore; readonly hooks: readonly HookSummary[] }): readonly HookSummary[] {
  return data.store.read<HooksProjection>(PROJECTION_KEYS.hooks)?.data?.hooks ?? data.hooks;
}

function publishHooks(data: { readonly store: InMemoryProjectionStore; readonly hookInvocations: readonly HookInvocationSummary[] }, hooks: readonly HookSummary[]): void {
  data.store.publish({ key: PROJECTION_KEYS.hooks, data: { hooks: Object.freeze([...hooks]), recentInvocations: data.hookInvocations }, health: "ready" });
}

function hookSummaryFromManifest(manifest: HookManifestDocument): HookSummary {
  return Object.freeze({ id: manifest.hook_id, version: manifest.version, title: manifest.title, lifecyclePoint: manifest.lifecycle_point, kind: manifest.kind, scope: manifest.scope, status: manifest.status, enabled: manifest.status === "enabled", order: manifest.priority ?? 100, orderingClass: manifest.scope, trust: manifest.scope === "workspace" ? "workspace-trusted" : "core-trusted", failurePolicy: manifest.failure_policy, executionMode: manifest.execution.mode, timeoutMs: manifest.execution.timeout_ms ?? 2_000, revision: 1, provenance: manifest.provenance ?? Object.freeze({}) });
}

function hookDetail(hook: HookSummary): HookRecordDetail {
  const manifest: HookManifestDocument = { hook_id: hook.id, name: hook.id.replace(/^hook[_-]/, ""), title: hook.title, version: hook.version, lifecycle_point: hook.lifecyclePoint, kind: hook.kind, scope: hook.scope, status: hook.status, priority: hook.order, execution: { mode: hook.executionMode, handler_ref: hook.executionMode === "sandboxed" ? "hooks/handler.py" : "harness.hooks.fixture", timeout_ms: hook.timeoutMs }, failure_policy: hook.failurePolicy, input_schema: { type: "object" }, output_schema: { type: "object" }, provenance: hook.provenance };
  return Object.freeze({ id: hook.id, name: manifest.name, title: hook.title, scope: hook.scope, ...(hook.scope === "workspace" ? { workspaceId: WORKSPACE_ID } : {}), status: hook.status, orderingClass: hook.orderingClass, trustClass: hook.trust, revision: hook.revision, versionId: `hook-version-${hook.id}`, manifest, contentHash: `fixture-${hook.version}`, createdAt: "2026-08-10T10:00:00Z", updatedAt: "2026-08-10T10:31:00Z" });
}

function fixtureHookResult(): HookExecutionResultDetail {
  return Object.freeze({ decision: "continue", patch: Object.freeze([]), annotations: Object.freeze({ source: "fixture" }), messages: Object.freeze([]), artifactRefs: Object.freeze([]), reason: "Fixture Hook accepted typed context", evidenceRefs: Object.freeze(["fixture://hook-result"]) });
}

function requireById<T extends { readonly id: string }>(items: readonly T[], id: string): T {
  const value = items.find((item) => item.id === id);
  if (value === undefined) throw new Error(`Fixture has no ${id}`);
  return value;
}
