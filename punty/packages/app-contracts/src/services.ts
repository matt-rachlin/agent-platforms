import type {
  AgentId,
  ArtifactId,
  HookId,
  ModelId,
  ProcessId,
  RepositoryId,
  RunId,
  SkillId,
  TaskId,
  ToolId,
  WorktreeId,
  WorkspaceId,
} from "./ids.ts";
import type {
  AgentSummary,
  ArtifactSummary,
  HookInvocationSummary,
  HookSummary,
  ProcessSummary,
  RepositorySummary,
  RunSummary,
  SkillSummary,
  TaskSummary,
  WorkspaceTreeEntry,
  WorkspaceSummary,
  WorktreeSummary,
} from "./projections.ts";
import type { JsonValue } from "./json.ts";
import type { CanonicalEvent } from "./events.ts";
import type { InteractiveSessionService } from "./interactive-sessions.ts";
import type {
  HookExecutionResultDetail,
  HookInvocationContextInput,
  HookManifestDocument,
  HookRecordDetail,
  SkillCatalogDetail,
  SkillCreateInput,
  SkillDefinitionDetail,
  SkillDeleteDetail,
  SkillEvaluationDetail,
  SkillLifecycleInput,
  SkillStatus,
  SkillTestInput,
  SkillVersionCreateInput,
  UserActionCommand,
} from "./lifecycle.ts";

export interface PageRequest {
  readonly cursor?: string;
  readonly limit?: number;
}

export interface Page<T> {
  readonly items: readonly T[];
  readonly nextCursor?: string;
}

export interface WorkspaceService {
  list(request?: PageRequest): Promise<Page<WorkspaceSummary>>;
  get(id: WorkspaceId): Promise<WorkspaceSummary>;
  /**
   * Records an operator trust decision. A `trusted` decision is also the only
   * durable record of Git activation consent, so the caller states the reason it
   * is asking for; the control plane persists it as trust evidence.
   */
  setTrust(id: WorkspaceId, trust: "trusted" | "restricted", reason?: string): Promise<WorkspaceSummary>;
}

/**
 * The two authoritative halves of a run's model route, named exactly as the
 * control plane names them. Inverting them is the classic failure against this
 * API: `modelProfile` is a *logical* routing profile such as
 * `logical/reasoning-large`, and an exact `provider:model` route belongs in
 * `modelSelection`. A `provider/model` string in `modelProfile` is refused with
 * a typed 422, and the run that accepted one before validation existed is
 * permanently unusable.
 */
export interface RunRouteUpdate {
  readonly modelProfile: string;
  /** Exact `provider:model` pin; omit to let the gateway route by profile. */
  readonly modelSelection?: string;
}

export interface RunService {
  list(workspaceId: WorkspaceId, request?: PageRequest): Promise<Page<RunSummary>>;
  get(id: RunId): Promise<RunSummary>;
  start(workspaceId: WorkspaceId, input: Readonly<Record<string, JsonValue>>): Promise<RunSummary>;
  cancel(id: RunId, expectedRevision?: number): Promise<void>;
  /**
   * Repoints the run's model route between turns. The control plane refuses an
   * unknown profile, an exact route in the profile field, and an exact route
   * that does not serve the requested profile; the rejection carries the
   * server's typed message, which callers must surface rather than swallow.
   */
  updateRoute(id: RunId, route: RunRouteUpdate): Promise<RunSummary>;
}

export interface TaskService {
  list(runId: RunId, request?: PageRequest): Promise<Page<TaskSummary>>;
  get(id: TaskId): Promise<TaskSummary>;
  update(
    id: TaskId,
    patch: Readonly<Record<string, JsonValue>>,
    expectedRevision: number,
  ): Promise<TaskSummary>;
}

export interface AgentService {
  list(runId: RunId, request?: PageRequest): Promise<Page<AgentSummary>>;
  get(id: AgentId): Promise<AgentSummary>;
  delegate(runId: RunId, input: Readonly<Record<string, JsonValue>>): Promise<AgentSummary>;
  requestStop(id: AgentId): Promise<void>;
}

export interface SkillResolution {
  readonly kind: "resolved" | "ambiguous" | "unavailable" | "not-found";
  readonly skill?: SkillSummary;
  readonly candidates?: readonly SkillSummary[];
  readonly reason?: string;
}

export interface SkillInvocation {
  readonly invocationId: string;
  readonly skillId: SkillId;
  readonly skillVersion: string;
  readonly correlationId: string;
  readonly status: "accepted" | "approval-required" | "rejected";
}

export interface SkillService {
  list(workspaceId: WorkspaceId): Promise<readonly SkillSummary[]>;
  get(skillId: SkillId, workspaceId?: WorkspaceId, runId?: RunId): Promise<SkillCatalogDetail>;
  create(input: SkillCreateInput, command: UserActionCommand): Promise<SkillCatalogDetail>;
  createVersion(skillId: SkillId, input: SkillVersionCreateInput, command: UserActionCommand): Promise<SkillCatalogDetail>;
  setStatus(skillId: SkillId, status: Exclude<SkillStatus, "draft">, input: SkillLifecycleInput, command: UserActionCommand): Promise<SkillDefinitionDetail>;
  test(skillId: SkillId, input: SkillTestInput, command: UserActionCommand): Promise<SkillEvaluationDetail>;
  delete(skillId: SkillId, input: SkillLifecycleInput, command: UserActionCommand): Promise<SkillDeleteDetail>;
  resolve(workspaceId: WorkspaceId, command: string): Promise<SkillResolution>;
  invoke(
    workspaceId: WorkspaceId,
    skillId: SkillId,
    input: Readonly<Record<string, JsonValue>>,
  ): Promise<SkillInvocation>;
}

export interface HookService {
  list(workspaceId: WorkspaceId): Promise<readonly HookSummary[]>;
  get(hookId: HookId): Promise<HookRecordDetail>;
  create(workspaceId: WorkspaceId | undefined, manifest: HookManifestDocument, command: UserActionCommand): Promise<HookRecordDetail>;
  createVersion(hookId: HookId, manifest: HookManifestDocument, expectedRevision: number, command: UserActionCommand): Promise<HookRecordDetail>;
  setEnabled(hookId: HookId, enabled: boolean, expectedRevision: number, command: UserActionCommand): Promise<HookSummary>;
  deprecate(hookId: HookId, expectedRevision: number, command: UserActionCommand): Promise<HookRecordDetail>;
  reorder(workspaceId: WorkspaceId, orderedHookIds: readonly HookId[]): Promise<readonly HookSummary[]>;
  recentInvocations(workspaceId: WorkspaceId, request?: PageRequest): Promise<Page<HookInvocationSummary>>;
  test(
    hookId: HookId,
    context: HookInvocationContextInput,
    command: UserActionCommand,
  ): Promise<HookExecutionResultDetail>;
  simulate(
    manifest: HookManifestDocument,
    context: HookInvocationContextInput,
    command: UserActionCommand,
  ): Promise<HookExecutionResultDetail>;
}

export interface WorktreeCreateRequest {
  readonly agentId: AgentId;
  readonly baseCommit: string;
  readonly branchHint?: string;
}

export interface IntegrationRequest {
  readonly worktreeId: WorktreeId;
  readonly exactCommit: string;
  readonly targetBranch: string;
  readonly evidenceIds: readonly string[];
}

export interface GitWorkspaceService {
  getWorkspaceStatus(workspaceId: WorkspaceId): Promise<WorkspaceGitStatusSummary>;
  listRepositories(workspaceId: WorkspaceId): Promise<readonly RepositorySummary[]>;
  getWorktree(id: WorktreeId): Promise<WorktreeSummary>;
  createAgentWorktree(repositoryId: RepositoryId, request: WorktreeCreateRequest): Promise<WorktreeSummary>;
  integrate(repositoryId: RepositoryId, request: IntegrationRequest): Promise<WorktreeSummary>;
}

export interface WorkspaceGitStatusSummary {
  readonly workspaceId: WorkspaceId;
  readonly repository: boolean;
  readonly clean: boolean;
  readonly branch?: string;
  readonly ahead: number;
  readonly behind: number;
  readonly conflictedPaths: readonly string[];
  readonly changedPaths: readonly string[];
}

export interface WorkspaceFileService {
  list(workspaceId: WorkspaceId, path?: string): Promise<readonly WorkspaceTreeEntry[]>;
}

export interface TranscriptService {
  snapshot(runId: RunId, afterSequence?: number): Promise<readonly CanonicalEvent[]>;
  workspaceSnapshot(workspaceId: WorkspaceId, afterGlobalSequence?: number): Promise<readonly CanonicalEvent[]>;
  send(
    runId: RunId,
    content: string,
    options?: {
      readonly mode?: "discuss" | "plan" | "execute" | "review";
      readonly addressedAgentId?: AgentId;
      /**
       * Per-message native reasoning level. Only legal when the run's exact
       * route advertises the level; omit for the provider's native default.
       */
      readonly reasoningEffort?: ReasoningEffort;
    },
  ): Promise<{ readonly accepted: boolean; readonly queuedAt: string }>;
}

export interface ApprovalService {
  list(runId?: RunId): Promise<readonly Readonly<Record<string, JsonValue>>[]>;
  decide(
    approvalId: string,
    decision: "approve" | "deny",
    scope?: "once" | "run" | "workspace",
    comment?: string,
  ): Promise<Readonly<Record<string, JsonValue>>>;
}

/**
 * Native reasoning levels the control plane accepts. There is no prompt-based
 * approximation: a level may only be sent when the exact route advertises a
 * native provider control that enumerates it, otherwise the request is refused.
 */
export const REASONING_EFFORTS = Object.freeze([
  "none",
  "enabled",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const);

export type ReasoningEffort = (typeof REASONING_EFFORTS)[number];

export interface ModelSummary {
  /** Exact route identity, `provider:model` — the value `model_selection` takes. */
  readonly id: ModelId;
  readonly provider: string;
  /** Provider-local model name, without the provider prefix. */
  readonly model: string;
  readonly displayName: string;
  readonly enabled: boolean;
  /** Provider health as last observed by the control plane. */
  readonly healthy: boolean;
  /** Logical routing profiles this exact route can serve. */
  readonly profiles: readonly string[];
  readonly capabilities: readonly string[];
  /**
   * Name of the route's native reasoning control (`ollama_think`,
   * `openai_reasoning_effort`, …). Absent when the route exposes none, in which
   * case no reasoning level may be offered for it.
   */
  readonly reasoningControl?: string;
  /** Exact levels the native control accepts; empty when there is no control. */
  readonly reasoningEfforts: readonly ReasoningEffort[];
}

export interface ModelService {
  list(workspaceId: WorkspaceId): Promise<readonly ModelSummary[]>;
  setEnabled(id: ModelId, enabled: boolean): Promise<ModelSummary>;
}

export interface ToolSummary {
  readonly id: ToolId;
  readonly displayName: string;
  readonly enabled: boolean;
  readonly requiredCapabilities: readonly string[];
}

export interface ToolService {
  list(workspaceId: WorkspaceId): Promise<readonly ToolSummary[]>;
  setEnabled(id: ToolId, enabled: boolean): Promise<ToolSummary>;
}

export interface ProcessService {
  list(runId: RunId): Promise<readonly ProcessSummary[]>;
  requestStop(id: ProcessId): Promise<void>;
  requestKill(id: ProcessId, approvalId: string): Promise<void>;
}

export interface ArtifactContent {
  readonly artifact: ArtifactSummary;
  readonly contentUrl: string;
  readonly sandbox: "download" | "isolated-frame" | "trusted-text";
}

export interface ArtifactService {
  list(runId: RunId, request?: PageRequest): Promise<Page<ArtifactSummary>>;
  get(id: ArtifactId): Promise<ArtifactContent>;
}

export interface ServiceCatalog {
  readonly workspaces: WorkspaceService;
  readonly runs: RunService;
  readonly tasks: TaskService;
  readonly agents: AgentService;
  readonly skills: SkillService;
  readonly hooks: HookService;
  readonly gitWorkspaces: GitWorkspaceService;
  readonly models: ModelService;
  readonly tools: ToolService;
  readonly processes: ProcessService;
  /**
   * Inventory, operator close and backend health for interactive managed
   * shells. The live terminal attachment is a host capability, not a catalog
   * service: see `interactive-sessions.ts`.
   */
  readonly interactiveSessions: InteractiveSessionService;
  readonly artifacts: ArtifactService;
  readonly workspaceFiles: WorkspaceFileService;
  readonly transcript: TranscriptService;
  readonly approvals: ApprovalService;
}

export type ServiceKey = keyof ServiceCatalog;
