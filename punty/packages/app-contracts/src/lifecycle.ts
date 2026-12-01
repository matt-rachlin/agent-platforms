import type { JsonValue } from "./json.ts";

export type JsonObject = Readonly<Record<string, JsonValue>>;

/** A caller-owned retry boundary. Reuse it only while retrying one user action. */
export interface UserActionCommand {
  readonly idempotencyKey: string;
}

/** Canonical commands exposed by the registry-driven Skill lifecycle editor. */
export const SKILL_LIFECYCLE_COMMAND_IDS = Object.freeze({
  create: "skill.create",
  createVersion: "skill.create-version",
  setStatus: "skill.set-status",
  test: "skill.test",
  delete: "skill.delete",
} as const);

/** Canonical commands exposed by the registry-driven Hook lifecycle editor. */
export const HOOK_LIFECYCLE_COMMAND_IDS = Object.freeze({
  create: "hook.create",
  createVersion: "hook.create-version",
  setEnabled: "hook.set-enabled",
  deprecate: "hook.deprecate",
  test: "hook.test",
  simulate: "hook.simulate",
} as const);

/**
 * Canonical workspace commands. Selecting and reloading rebind projections and
 * therefore need a host action; confirming Git activation is an authoritative
 * trust decision. They are command ids, not widget-local handlers, so a host
 * that cannot honour one makes the control state its reason instead of
 * appearing live.
 */
export const WORKSPACE_COMMAND_IDS = Object.freeze({
  select: "workspace.select",
  reload: "workspace.reload",
  confirmGitActivation: "workspace.confirm-git-activation",
} as const);

/**
 * Canonical run commands. Repointing the model route is an authoritative
 * mutation (`PATCH /api/v1/runs/{run_id}`), so it is a command with a typed
 * failure rather than a widget-local service call: widgets may only read.
 */
export const RUN_COMMAND_IDS = Object.freeze({
  start: "run.start",
  setRoute: "run.set-route",
} as const);

/**
 * Interactive managed shells. Ending a session is an authoritative mutation
 * (`DELETE /api/v1/workspaces/{id}/pty/sessions/{session_id}`) that removes a
 * live container, so it is a command with a typed failure rather than a widget
 * calling a service directly.
 */
export const SHELL_COMMAND_IDS = Object.freeze({
  close: "shell.close",
} as const);

export type ShellCommandId = (typeof SHELL_COMMAND_IDS)[keyof typeof SHELL_COMMAND_IDS];
export type RunCommandId = (typeof RUN_COMMAND_IDS)[keyof typeof RUN_COMMAND_IDS];
export type WorkspaceCommandId = (typeof WORKSPACE_COMMAND_IDS)[keyof typeof WORKSPACE_COMMAND_IDS];
export type SkillLifecycleCommandId = (typeof SKILL_LIFECYCLE_COMMAND_IDS)[keyof typeof SKILL_LIFECYCLE_COMMAND_IDS];
export type HookLifecycleCommandId = (typeof HOOK_LIFECYCLE_COMMAND_IDS)[keyof typeof HOOK_LIFECYCLE_COMMAND_IDS];

export type SkillScope = "system" | "user" | "workspace" | "run";
export type SkillStatus = "draft" | "enabled" | "disabled" | "deprecated";
export type SkillExecutionMode = "inline" | "delegate" | "workflow";

export interface SkillExecutionDocument {
  readonly mode: SkillExecutionMode;
  readonly workflow_ref?: string;
  readonly agent_profile_ref?: string;
}

export interface SkillInstructionsDocument {
  readonly entrypoint: string;
  readonly modules?: readonly string[];
}

export interface SkillCapabilityPolicyDocument {
  readonly required: readonly string[];
  readonly mcp_servers?: readonly string[];
  readonly api_scopes?: readonly string[];
  readonly connection_ids?: readonly string[];
  readonly maximum_side_effect?: "read_only" | "workspace_write" | "external_read" | "external_write" | "host_control" | "credentialed_action" | "destructive";
  readonly allow_network?: boolean;
  readonly readable_paths?: readonly string[];
  readonly writable_paths?: readonly string[];
  readonly may_spawn_agents?: boolean;
  readonly max_children?: number;
  readonly approval_class?: string;
}

export interface SkillLimitsDocument {
  readonly max_cost_usd?: number;
  readonly max_seconds?: number;
  readonly max_tool_calls?: number;
  readonly max_argument_bytes?: number;
  readonly max_result_bytes?: number;
}

/** The versioned declarative document; property names intentionally match the public schema. */
export interface SkillManifestDocument {
  readonly schema_version?: 1;
  readonly skill_id?: string;
  readonly name: string;
  readonly title: string;
  readonly description: string;
  readonly version: string;
  readonly command: string;
  readonly aliases?: readonly string[];
  readonly namespace?: SkillScope;
  readonly scope: SkillScope;
  readonly owner: string;
  readonly status: SkillStatus;
  readonly tags?: readonly string[];
  readonly execution: SkillExecutionDocument;
  readonly instructions: SkillInstructionsDocument;
  readonly capability_policy: SkillCapabilityPolicyDocument;
  readonly allowed_models?: readonly string[];
  readonly tool_policy_ref?: string;
  readonly context_policy_ref?: string;
  readonly memory_policy_ref?: string;
  readonly hook_bindings?: readonly string[];
  readonly arguments_schema: JsonObject | string;
  readonly result_schema: JsonObject | string;
  readonly limits?: SkillLimitsDocument;
  readonly compatibility?: JsonObject;
  readonly evaluations?: readonly string[];
  readonly examples?: readonly string[];
  readonly provenance: JsonObject;
  readonly signature?: JsonObject | null;
}

export interface SkillPackageDocument {
  readonly manifest: SkillManifestDocument;
  readonly files: Readonly<Record<string, string>>;
}

export interface SkillDefinitionDetail {
  readonly id: string;
  readonly name: string;
  readonly title: string;
  readonly description: string;
  readonly scope: SkillScope;
  readonly workspaceId?: string;
  readonly owner: string;
  readonly status: SkillStatus;
  readonly revision: number;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface CompiledSkillDetail {
  readonly instructionText: string;
  readonly modules: Readonly<Record<string, string>>;
  readonly fileHashes: Readonly<Record<string, string>>;
  readonly contentHash: string;
}

export interface SkillVersionDetail {
  readonly id: string;
  readonly skillId: string;
  readonly semanticVersion: string;
  readonly command: `/${string}`;
  readonly aliases: readonly `/${string}`[];
  readonly executionMode: SkillExecutionMode;
  readonly manifest: SkillManifestDocument;
  readonly compiled: CompiledSkillDetail;
  readonly contentHash: string;
  readonly provenance: JsonObject;
  readonly createdAt: string;
}

export interface SkillCatalogDetail {
  readonly definition: SkillDefinitionDetail;
  readonly version: SkillVersionDetail;
}

export interface SkillCreateInput {
  readonly workspaceId: string;
  readonly runId?: string;
  readonly package: SkillPackageDocument;
}

export interface SkillVersionCreateInput extends SkillCreateInput {
  readonly expectedRevision: number;
}

export interface SkillLifecycleInput {
  readonly workspaceId: string;
  readonly runId?: string;
  readonly expectedRevision: number;
}

export interface SkillTestInput {
  readonly workspaceId: string;
  readonly runId?: string;
  readonly suiteRef?: string;
}

export interface SkillEvaluationDetail {
  readonly id: string;
  readonly skillVersionId: string;
  readonly status: "running" | "passed" | "failed";
  readonly result: JsonObject;
  readonly evidenceRefs: readonly string[];
  readonly createdAt: string;
}

export interface SkillDeleteDetail {
  readonly skillId: string;
  readonly deleted: boolean;
  readonly definition?: SkillDefinitionDetail;
}

export const HOOK_LIFECYCLE_POINTS = [
  "workspace.before_trust", "workspace.after_trust", "workspace.before_open", "workspace.after_open", "workspace.before_close",
  "command.before_validate", "command.after_accept", "run.before_start", "run.after_finish", "run.on_error", "run.on_cancel",
  "agent.before_instantiate", "agent.after_instantiate", "agent.before_turn", "agent.after_turn", "agent.after_finish", "team.after_compose",
  "context.before_build", "context.after_build", "memory.before_write", "memory.after_write", "memory.after_retrieve",
  "model.before_route", "model.before_call", "model.after_call", "model.on_error", "tool.before_authorize", "tool.before_execute",
  "tool.after_execute", "tool.on_error", "process.before_spawn", "process.after_spawn", "process.on_exit", "artifact.before_promote",
  "artifact.after_promote", "approval.requested", "approval.decided", "git.before_commit", "git.after_commit", "git.before_integrate",
  "git.after_integrate", "git.before_push", "git.after_push", "event.after_append",
] as const;

export type HookLifecyclePoint = (typeof HOOK_LIFECYCLE_POINTS)[number];
export type HookKind = "observer" | "validator" | "transformer" | "wrapper" | "action";
export type HookScope = "system" | "user" | "workspace";
export type HookStatus = "draft" | "enabled" | "disabled" | "deprecated";
export type HookExecutionMode = "builtin" | "service" | "sandboxed";
export type HookFailurePolicy = "fail_closed" | "fail_open" | "approval";

export interface HookExecutionDocument {
  readonly mode: HookExecutionMode;
  readonly handler_ref: string;
  readonly handler_sha256?: string;
  readonly handler_git_blob?: string;
  readonly handler_git_commit?: string;
  readonly synchronous?: boolean;
  readonly timeout_ms?: number;
}

export interface HookManifestDocument {
  readonly hook_id: string;
  readonly name: string;
  readonly title: string;
  readonly version: string;
  readonly lifecycle_point: HookLifecyclePoint;
  readonly kind: HookKind;
  readonly scope: HookScope;
  readonly status: HookStatus;
  readonly priority?: number;
  readonly before?: readonly string[];
  readonly after?: readonly string[];
  readonly conditions?: JsonObject;
  readonly execution: HookExecutionDocument;
  readonly failure_policy: HookFailurePolicy;
  readonly retry_policy?: { readonly max_attempts?: number; readonly backoff_ms?: number };
  readonly required_capabilities?: readonly string[];
  readonly secret_refs?: readonly string[];
  readonly input_schema: JsonObject;
  readonly output_schema: JsonObject;
  readonly mutation_policy?: { readonly allowed?: boolean; readonly paths?: readonly string[] };
  readonly provenance?: JsonObject;
}

export interface HookRecordDetail {
  readonly id: string;
  readonly name: string;
  readonly title: string;
  readonly scope: HookScope;
  readonly workspaceId?: string;
  readonly status: HookStatus;
  readonly orderingClass: string;
  readonly trustClass: string;
  readonly revision: number;
  readonly versionId: string;
  readonly manifest: HookManifestDocument;
  readonly contentHash: string;
  readonly createdAt: string;
  readonly updatedAt: string;
}

export interface HookInvocationContextInput {
  readonly workspaceId: string;
  readonly payload: JsonObject;
  readonly runId?: string;
  readonly turnId?: string;
  readonly taskId?: string;
  readonly agentInstanceId?: string;
  readonly actorType?: "operator" | "agent" | "system" | "service";
  readonly actorId?: string;
  readonly correlationId: string;
  readonly causationId?: string;
  readonly effectiveCapabilities?: readonly string[];
}

export interface HookExecutionResultDetail {
  readonly decision: "continue" | "deny" | "approval_required" | "retry";
  readonly patch: readonly JsonObject[];
  readonly annotations: JsonObject;
  readonly messages: readonly string[];
  readonly artifactRefs: readonly string[];
  readonly reason: string;
  readonly evidenceRefs: readonly string[];
  readonly approvalId?: string;
}
