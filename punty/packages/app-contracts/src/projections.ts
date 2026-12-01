import type {
  AgentId,
  ArtifactId,
  HookId,
  ProcessId,
  ProjectionKey,
  RepositoryId,
  RunId,
  SkillId,
  TaskId,
  WorktreeId,
  WorkspaceId,
} from "./ids.ts";
import type { JsonValue } from "./json.ts";
import type {
  HookExecutionMode,
  HookFailurePolicy,
  HookKind,
  HookLifecyclePoint,
  HookScope,
  HookStatus,
  SkillExecutionMode,
  SkillScope,
  SkillStatus,
} from "./lifecycle.ts";

export const PROJECTION_KEYS = {
  workspaces: "workspaces",
  runs: "runs",
  tasks: "tasks",
  agents: "agents",
  skills: "skills.catalog",
  hooks: "hooks.registry",
  gitWorkspaces: "git.workspaces",
  models: "models",
  tools: "tools",
  processes: "processes",
  artifacts: "artifacts",
  transcript: "transcript",
  approvals: "approvals",
  workspaceTree: "workspace.tree",
  conversations: "conversations",
  telemetry: "telemetry",
} as const;

export type ProjectionHealth =
  | "loading"
  | "ready"
  | "stale"
  | "degraded"
  | "unavailable";

export interface ProjectionProblem {
  readonly code: string;
  readonly message: string;
  readonly retryable: boolean;
  readonly observedAt: string;
}

export interface ProjectionRecord<T> {
  readonly key: ProjectionKey;
  readonly health: ProjectionHealth;
  readonly revision: number;
  readonly cursor?: string;
  readonly updatedAt?: string;
  readonly data?: T;
  readonly problem?: ProjectionProblem;
}

export interface WorkspaceSummary {
  readonly id: WorkspaceId;
  readonly name: string;
  readonly trust: "untrusted" | "trusted" | "restricted";
  readonly activeRunIds: readonly RunId[];
  /**
   * Durable operator confirmation that this workspace may be placed under Git
   * authority (`trust_evidence.git_activation_confirmed`). The agent factory
   * refuses to instantiate an agent in a workspace that has neither a
   * repository nor this confirmation, so the UI must be able to read it and
   * offer the trust decision that records it.
   */
  readonly gitActivationConfirmed: boolean;
}

export interface RunSummary {
  readonly id: RunId;
  readonly workspaceId: WorkspaceId;
  readonly state: "queued" | "running" | "waiting" | "completed" | "failed" | "cancelled";
  readonly startedAt?: string;
  readonly finishedAt?: string;
  /**
   * The run's authoritative logical routing profile (`model_profile`). Present
   * for every live run; absent only where an adapter cannot read it.
   */
  readonly modelProfile?: string;
  /**
   * The run's exact `provider:model` pin (`model_selection`). Absent means the
   * gateway chooses a route from the profile at call time.
   */
  readonly modelSelection?: string;
}

export interface TaskSummary {
  readonly id: TaskId;
  readonly runId: RunId;
  readonly title: string;
  readonly state: "pending" | "ready" | "running" | "blocked" | "review" | "completed" | "failed";
  readonly assigneeId?: AgentId;
  readonly revision: number;
}

export interface AgentSummary {
  readonly id: AgentId;
  readonly runId: RunId;
  readonly name: string;
  readonly role: string;
  readonly state: "starting" | "active" | "waiting" | "stopping" | "stopped" | "failed";
  readonly parentAgentId?: AgentId;
  readonly workerColor?: string;
}

export interface SkillSummary {
  readonly id: SkillId;
  readonly version: string;
  readonly revision: number;
  readonly command: `/${string}`;
  readonly title: string;
  readonly description: string;
  readonly aliases: readonly `/${string}`[];
  readonly scope: SkillScope;
  readonly status: SkillStatus;
  readonly executionMode: SkillExecutionMode;
  readonly provenance: Readonly<Record<string, JsonValue>>;
  readonly contentHash?: string;
  readonly collision: boolean;
  readonly enabled: boolean;
  readonly eligible: boolean;
  readonly unavailableReason?: string;
  readonly requiredCapabilities: readonly string[];
}

export interface HookSummary {
  readonly id: HookId;
  readonly version: string;
  readonly title: string;
  readonly lifecyclePoint: HookLifecyclePoint;
  readonly kind: HookKind;
  readonly scope: HookScope;
  readonly status: HookStatus;
  readonly enabled: boolean;
  readonly order: number;
  readonly orderingClass: string;
  readonly trust: string;
  readonly failurePolicy: HookFailurePolicy;
  readonly executionMode: HookExecutionMode;
  readonly timeoutMs: number;
  readonly revision: number;
  readonly provenance: Readonly<Record<string, JsonValue>>;
}

export interface HookInvocationSummary {
  readonly id: string;
  readonly hookId: HookId;
  readonly hookVersionId: string;
  readonly workspaceId: WorkspaceId;
  readonly runId?: RunId;
  readonly lifecyclePoint: HookLifecyclePoint;
  readonly status: "pending" | "running" | "approval-required" | "succeeded" | "failed" | "timed-out" | "skipped";
  readonly createdAt: string;
  readonly updatedAt: string;
  readonly startedAt?: string;
  readonly finishedAt?: string;
  readonly decision?: string;
  readonly approvalId?: string;
  readonly error?: string;
  readonly recursionDepth: number;
  readonly correlationId: string;
}

export interface WorktreeSummary {
  readonly id: WorktreeId;
  readonly repositoryId: RepositoryId;
  readonly agentId?: AgentId;
  readonly branch: string;
  readonly baseCommit: string;
  readonly headCommit: string;
  readonly state: "allocating" | "active" | "locked" | "released" | "retained" | "missing" | "blocked";
  readonly workingTree: "clean" | "dirty" | "conflicted" | "unknown";
  readonly purpose: "main" | "agent" | "reviewer" | "integration";
  readonly writable: boolean;
  readonly privateRemote: "unconfigured" | "healthy" | "degraded" | "unavailable";
}

/**
 * The canonical checkout is not a linked-worktree resource and therefore has no
 * worktree ID or lease. Keep its repository status separate from linked records
 * so adapters cannot accidentally project primary cleanliness onto every agent.
 */
export interface OperatorWorktreeSummary {
  readonly branch?: string;
  readonly headCommit?: string;
  readonly workingTree: "clean" | "dirty" | "conflicted" | "unknown";
  readonly protection: "protected" | "unknown";
  readonly authority: "operator-only" | "unknown";
}

export interface RepositorySummary {
  readonly id: RepositoryId;
  readonly workspaceId: WorkspaceId;
  readonly displayName: string;
  /** Present only when an integration record identifies its exact linked worktree. */
  readonly integrationBranch?: string;
  /** Live adapters provide this from the canonical repository status projection. */
  readonly operatorWorktree?: OperatorWorktreeSummary;
  readonly mainWorktreeProtected: boolean;
  readonly remoteName?: string;
  readonly remoteVisibility: "absent" | "private" | "public" | "unknown";
  readonly trust: "untrusted" | "trusted" | "restricted";
  readonly state: "ready" | "degraded" | "conflicted" | "unavailable";
  readonly worktrees: readonly WorktreeSummary[];
}

export interface ProcessSummary {
  readonly id: ProcessId;
  /**
   * Optional: an interactive managed shell is bound to a workspace and may have
   * been opened without a run, so there is no run to name for it.
   */
  readonly runId?: RunId;
  readonly agentId?: AgentId;
  readonly kind: "shell" | "tool" | "service";
  readonly state: "starting" | "running" | "stopping" | "exited" | "failed";
  readonly startedAt: string;
  readonly command?: string;
  readonly pid?: number;
  readonly cpuPercent?: number;
  readonly memoryBytes?: number;
  readonly sandboxId?: string;
  readonly exitCode?: number;
  /**
   * Why a finished managed process ended, verbatim from the control plane
   * (`idle_timeout`, `output_limit_exceeded`, `operator_closed`, …). Absent
   * while it is still running, and absent when the backend states no reason.
   */
  readonly reason?: string;
}

export interface ArtifactSummary {
  readonly id: ArtifactId;
  readonly runId: RunId;
  readonly name: string;
  readonly mediaType: string;
  readonly sizeBytes: number;
  readonly createdAt: string;
}

export interface TranscriptEntry {
  readonly id: string;
  readonly kind: string;
  readonly author: string;
  readonly role: "user" | "primary-agent" | "delegated-agent" | "system" | "tool";
  readonly occurredAt: string;
  readonly agentId?: AgentId;
  readonly data: JsonValue;
  readonly mediaType?: string;
  readonly tags?: readonly string[];
}

export interface TranscriptProjection {
  readonly entries: readonly TranscriptEntry[];
  readonly scope: "primary" | "delegated-agent";
}

export interface ApprovalSummary {
  readonly id: string;
  readonly workspaceId: WorkspaceId;
  readonly runId?: RunId;
  readonly state: "pending" | "approved" | "denied" | "expired";
  readonly kind: string;
  readonly title: string;
  readonly summary: string;
  readonly createdAt: string;
}

export interface WorkspaceTreeEntry {
  readonly path: string;
  readonly name: string;
  readonly kind: "file" | "directory";
  readonly depth: number;
  readonly gitState?: "modified" | "added" | "untracked" | "conflicted";
}

export interface WorkspaceTreeProjection {
  readonly workspaceId: WorkspaceId;
  readonly entries: readonly WorkspaceTreeEntry[];
}

export interface ConversationSummary {
  readonly id: string;
  readonly title: string;
  readonly description: string;
  readonly state: string;
  readonly updatedAt: string;
  readonly agentCount: number;
}

export interface TelemetryProjection {
  readonly fiveHourPercent: number;
  readonly weeklyPercent: number;
  readonly contextTokens: number;
  readonly activity: string;
}

export interface SkillsProjection {
  readonly skills: readonly SkillSummary[];
  readonly resolvedCommands: Readonly<Record<string, SkillId>>;
}

export interface HooksProjection {
  readonly hooks: readonly HookSummary[];
  readonly recentInvocations: readonly HookInvocationSummary[];
}

export interface GitWorkspacesProjection {
  readonly repositories: readonly RepositorySummary[];
}

export interface ProjectionDataMap {
  readonly [PROJECTION_KEYS.workspaces]: readonly WorkspaceSummary[];
  readonly [PROJECTION_KEYS.runs]: readonly RunSummary[];
  readonly [PROJECTION_KEYS.tasks]: readonly TaskSummary[];
  readonly [PROJECTION_KEYS.agents]: readonly AgentSummary[];
  readonly [PROJECTION_KEYS.skills]: SkillsProjection;
  readonly [PROJECTION_KEYS.hooks]: HooksProjection;
  readonly [PROJECTION_KEYS.gitWorkspaces]: GitWorkspacesProjection;
  readonly [PROJECTION_KEYS.processes]: readonly ProcessSummary[];
  readonly [PROJECTION_KEYS.artifacts]: readonly ArtifactSummary[];
  readonly [PROJECTION_KEYS.transcript]: TranscriptProjection;
  readonly [PROJECTION_KEYS.approvals]: readonly ApprovalSummary[];
  readonly [PROJECTION_KEYS.workspaceTree]: WorkspaceTreeProjection;
  readonly [PROJECTION_KEYS.conversations]: readonly ConversationSummary[];
  readonly [PROJECTION_KEYS.telemetry]: TelemetryProjection;
  readonly [key: string]: unknown;
}

export interface ProjectionReader {
  read<T = unknown>(key: ProjectionKey): ProjectionRecord<T> | undefined;
  select<TSource, TResult>(
    key: ProjectionKey,
    selector: (value: TSource | undefined, record: ProjectionRecord<TSource> | undefined) => TResult,
  ): TResult;
  subscribe(keys: readonly ProjectionKey[], listener: () => void): () => void;
}
