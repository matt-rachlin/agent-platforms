import type {
  AgentSummary,
  ArtifactSummary,
  InteractiveSessionSummary,
  HookInvocationSummary,
  HookExecutionResultDetail,
  HookInvocationContextInput,
  HookLifecyclePoint,
  HookManifestDocument,
  HookRecordDetail,
  HookSummary,
  JsonValue,
  ModelSummary,
  Page,
  ReasoningEffort,
  RepositorySummary,
  RunSummary,
  ServiceCatalog,
  SkillResolution,
  SkillCatalogDetail,
  SkillDefinitionDetail,
  SkillEvaluationDetail,
  SkillLifecycleInput,
  SkillSummary,
  SkillVersionCreateInput,
  TaskSummary,
  ToolSummary,
  WorktreeSummary,
  WorkspaceSummary,
} from "@punty/app-contracts";
import { REASONING_EFFORTS } from "@punty/app-contracts";
import { decodeCanonicalEvent, type BrowserHttpClient, type GeneratedServiceClientFactory } from "./browser-platform.ts";
import { mapInteractiveSessionLimits } from "./interactive-session-transport.ts";

export class ServiceCapabilityUnavailableError extends Error {
  readonly capability: string;

  constructor(capability: string, reason: string) {
    super(reason);
    this.name = "ServiceCapabilityUnavailableError";
    this.capability = capability;
  }
}

/** Maps the live FastAPI v1 wire format into the stable widget-facing service catalog. */
export function createPuntyServiceClientFactory(): GeneratedServiceClientFactory {
  return Object.freeze({
    create(client: BrowserHttpClient): ServiceCatalog {
      return createServiceCatalog(client);
    },
  });
}

function createServiceCatalog(client: BrowserHttpClient): ServiceCatalog {
  const catalog: ServiceCatalog = {
    workspaces: {
      async list() {
        const rows = await client.request<readonly RawWorkspace[]>({ method: "GET", path: "/api/v1/workspaces" });
        return page(rows.map(mapWorkspace));
      },
      async get(id) {
        return mapWorkspace(await client.request<RawWorkspace>({ method: "GET", path: `/api/v1/workspaces/${id}` }));
      },
      async setTrust(id, trust, reason) {
        const stated = (reason ?? "").trim();
        return mapWorkspace(await client.request<RawWorkspace>({
          method: "POST",
          path: `/api/v1/workspaces/${id}/trust`,
          body: {
            decision: trust === "trusted" ? "trust" : "block",
            reason: stated.length > 0 && stated.length <= 2000 ? stated : "Operator decision from desktop workbench",
            evidence_refs: [],
          },
        }));
      },
    },
    runs: {
      async list(workspaceId) {
        const rows = await client.request<readonly RawRun[]>({
          method: "GET",
          path: `/api/v1/workspaces/${workspaceId}/runs`,
        });
        return page(rows.map(mapRun));
      },
      async get(id) {
        return mapRun(await client.request<RawRun>({ method: "GET", path: `/api/v1/runs/${id}` }));
      },
      async start(workspaceId, input) {
        return mapRun(await client.request<RawRun>({
          method: "POST",
          path: `/api/v1/workspaces/${workspaceId}/runs`,
          body: input,
        }));
      },
      async cancel(id) {
        await client.request({ method: "POST", path: `/api/v1/runs/${id}/cancel` });
      },
      async updateRoute(id, route) {
        // `model_profile` is the logical profile and `model_selection` the exact
        // `provider:model` pin. The control plane refuses the inversion with a
        // typed 422; asserting it here means a caller that swaps them fails at
        // the adapter with the same meaning instead of blaming the server.
        const profile = route.modelProfile.trim();
        if (profile.length === 0 || profile.length > 200) throw new Error("model_profile must be a 1-200 character logical profile");
        if (profile.includes(":")) throw new Error(`model_profile takes a logical profile, not the exact route ${profile}; pass an exact provider:model route as model_selection`);
        const selection = route.modelSelection?.trim();
        if (selection !== undefined && !/^[^:]+:.+$/.test(selection)) throw new Error(`model_selection must be an exact provider:model route, received ${selection}`);
        return mapRun(await client.request<RawRun>({
          method: "PATCH",
          path: `/api/v1/runs/${id}`,
          body: { model_profile: profile, model_selection: selection ?? null },
        }));
      },
    },
    tasks: {
      async list(runId) {
        const rows = await client.request<readonly RawTask[]>({ method: "GET", path: `/api/v1/runs/${runId}/tasks` });
        return page(rows.map(mapTask));
      },
      get: () => unavailable("tasks.get", "The v1 API has no task-by-id read route; use the run projection."),
      async update(id, update, _expectedRevision) {
        return mapTask(await client.request<RawTask>({ method: "PATCH", path: `/api/v1/tasks/${id}`, body: update }));
      },
    },
    agents: {
      async list(runId) {
        const rows = await client.request<readonly RawAgent[]>({ method: "GET", path: `/api/v1/runs/${runId}/agents` });
        return page(rows.map(mapAgent));
      },
      get: () => unavailable("agents.get", "The v1 API exposes agents only through a run-scoped projection."),
      delegate: () => unavailable("agents.delegate", "Delegation remains runtime-authoritative and has no direct v1 route."),
      requestStop: () => unavailable("agents.stop", "Agent stop has no direct v1 route."),
    },
    skills: {
      async list(workspaceId) {
        const rows = await client.request<readonly RawSkillCatalogSummary[]>({
          method: "GET",
          path: "/api/v1/skills",
          query: { workspace_id: workspaceId },
        });
        return mapSkillCatalog(rows);
      },
      async get(skillId, workspaceId, runId) {
        return mapSkillDetail(await client.request<RawSkillEntry>({
          method: "GET",
          path: `/api/v1/skills/${skillId}`,
          query: { workspace_id: workspaceId, run_id: runId },
        }));
      },
      async create(input, command) {
        return mapSkillDetail(await client.request<RawSkillEntry>({
          method: "POST",
          path: "/api/v1/skills",
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: skillCreateBody(input),
        }));
      },
      async createVersion(skillId, input, command) {
        return mapSkillDetail(await client.request<RawSkillEntry>({
          method: "POST",
          path: `/api/v1/skills/${skillId}/versions`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: skillVersionCreateBody(input),
        }));
      },
      async setStatus(skillId, status, input, command) {
        const raw = await client.request<RawSkillDefinition>({
          method: "POST",
          path: `/api/v1/skills/${skillId}/${status === "deprecated" ? "deprecate" : status === "enabled" ? "enable" : "disable"}`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: skillLifecycleBody(input),
        });
        return mapSkillDefinition(raw);
      },
      async test(skillId, input, command) {
        return mapSkillEvaluation(await client.request<RawSkillEvaluation>({
          method: "POST",
          path: `/api/v1/skills/${skillId}/test`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: {
            workspace_id: input.workspaceId,
            ...(input.runId === undefined ? {} : { run_id: input.runId }),
            ...(input.suiteRef === undefined ? {} : { suite_ref: input.suiteRef }),
          },
        }));
      },
      async delete(skillId, input, command) {
        const raw = await client.request<RawSkillDelete>({
          method: "DELETE",
          path: `/api/v1/skills/${skillId}`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: skillLifecycleBody(input),
        });
        return Object.freeze({
          skillId: raw.skill_id,
          deleted: raw.deleted,
          ...(raw.definition === null ? {} : { definition: mapSkillDefinition(raw.definition) }),
        });
      },
      async resolve(workspaceId, command) {
        const raw = await client.request<RawSkillResolution>({
          method: "POST",
          path: "/api/v1/skills/resolve",
          idempotencyKey: idempotencyKey("resolve", workspaceId, command),
          body: { workspace_id: workspaceId, command_text: command },
        });
        return mapSkillResolution(raw);
      },
      async invoke(workspaceId, skillId, input) {
        const raw = await client.request<RawSkillInvocation>({
          method: "POST",
          path: "/api/v1/skills/invoke",
          idempotencyKey: freshIdempotencyKey("invoke"),
          body: { workspace_id: workspaceId, skill_ref: { skill_id: skillId }, arguments: input },
        });
        return Object.freeze({
          invocationId: raw.id,
          skillId: raw.skill_id,
          skillVersion: raw.skill_version_id,
          correlationId: raw.correlation_id,
          status: raw.state === "approval_required" ? "approval-required" : deniedSkillStates.has(raw.state) ? "rejected" : "accepted",
        });
      },
    },
    hooks: {
      async list(workspaceId) {
        const rows = await client.request<readonly RawHook[]>({
          method: "GET",
          path: "/api/v1/hooks",
          query: { workspace_id: workspaceId, include_disabled: true },
        });
        return Object.freeze(rows.map(mapHook));
      },
      async get(hookId) {
        return mapHookRecord(await client.request<RawHook>({ method: "GET", path: `/api/v1/hooks/${hookId}` }));
      },
      async create(workspaceId, manifest, command) {
        return mapHookRecord(await client.request<RawHook>({
          method: "POST",
          path: "/api/v1/hooks",
          query: { workspace_id: workspaceId },
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: manifest as unknown as JsonValue,
        }));
      },
      async createVersion(hookId, manifest, expectedRevision, command) {
        return mapHookRecord(await client.request<RawHook>({
          method: "POST",
          path: `/api/v1/hooks/${hookId}/versions`,
          query: { expected_revision: expectedRevision },
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: manifest as unknown as JsonValue,
        }));
      },
      async setEnabled(hookId, enabled, expectedRevision, command) {
        const operation = enabled ? "enable" : "disable";
        const raw = await client.request<RawHook>({
          method: "POST",
          path: `/api/v1/hooks/${hookId}/${operation}`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: { expected_revision: expectedRevision },
        });
        return mapHook(raw);
      },
      async deprecate(hookId, expectedRevision, command) {
        return mapHookRecord(await client.request<RawHook>({
          method: "DELETE",
          path: `/api/v1/hooks/${hookId}`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: { expected_revision: expectedRevision },
        }));
      },
      reorder: () => unavailable("hooks.reorder", "Hook order is compiler-owned and the v1 API has no manual reorder route."),
      async recentInvocations(workspaceId, request) {
        const rows = await client.request<readonly RawHookInvocation[]>({
          method: "GET",
          path: `/api/v1/workspaces/${workspaceId}/hook-invocations`,
          query: { limit: request?.limit ?? 100 },
        });
        return page(rows.map(mapHookInvocation));
      },
      async test(hookId, context, command) {
        return mapHookExecutionResult(await client.request<RawHookResult>({
          method: "POST",
          path: `/api/v1/hooks/${hookId}/test`,
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: hookContextBody(context),
        }));
      },
      async simulate(manifest, context, command) {
        return mapHookExecutionResult(await client.request<RawHookResult>({
          method: "POST",
          path: "/api/v1/hooks/simulate",
          idempotencyKey: requireUserActionKey(command.idempotencyKey),
          body: { manifest: manifest as unknown as JsonValue, context: hookContextBody(context) },
        }));
      },
    },
    gitWorkspaces: {
      async getWorkspaceStatus(workspaceId) {
        const raw = await client.request<RawGitStatus>({ method: "GET", path: `/api/v1/workspaces/${workspaceId}/git/status` });
        return Object.freeze({
          workspaceId: raw.workspace_id,
          repository: raw.repository,
          clean: raw.clean,
          ...(raw.branch?.head === null || raw.branch?.head === undefined ? {} : { branch: raw.branch.head }),
          ahead: raw.branch?.ahead ?? 0,
          behind: raw.branch?.behind ?? 0,
          conflictedPaths: Object.freeze(raw.entries.filter(isConflictedGitEntry).map((entry) => entry.path)),
          changedPaths: Object.freeze(raw.entries.map((entry) => entry.path)),
        });
      },
      async listRepositories(workspaceId) {
        const repository = await client.request<RawRepository>({ method: "GET", path: `/api/v1/workspaces/${workspaceId}/repository` });
        const [worktrees, remotes, integrations, status] = await Promise.all([
          client.request<readonly RawWorktree[]>({ method: "GET", path: `/api/v1/repositories/${repository.id}/worktrees` }),
          client.request<readonly RawRemote[]>({ method: "GET", path: `/api/v1/repositories/${repository.id}/remotes` }),
          client.request<readonly RawIntegration[]>({ method: "GET", path: `/api/v1/repositories/${repository.id}/integrations` }),
          client.request<RawGitStatus>({ method: "GET", path: `/api/v1/repositories/${repository.id}/status` }),
        ]);
        const remote = remotes.find((item) => item.name === repository.remote_name) ?? remotes[0];
        const remotePosture: WorktreeSummary["privateRemote"] = remote?.visibility === "private" ? "healthy" : remote === undefined || remote.visibility === "local" ? "unconfigured" : "degraded";
        const integrationWorktreeStates = new Map<string, WorktreeSummary["workingTree"]>();
        const integrationWorktreeIds = new Set<string>();
        for (const integration of integrations) {
          const worktreeId = integrationWorktreeId(integration);
          if (worktreeId !== undefined) integrationWorktreeIds.add(worktreeId);
          if (worktreeId !== undefined && integration.state === "conflicted") {
            integrationWorktreeStates.set(worktreeId, "conflicted");
          }
        }
        const conflicted = integrations.some((integration) => integration.state === "conflicted") || status.entries.some(isConflictedGitEntry);
        const state: RepositorySummary["state"] = conflicted ? "conflicted" : repository.status === "active" ? "ready" : repository.status === "initializing" || repository.status === "recovery_required" ? "degraded" : "unavailable";
        const activeIntegrationBranches = new Set(integrations
          .filter((integration) => integration.state !== "promoted" && integration.state !== "aborted")
          .map(integrationWorktreeId)
          .map((worktreeId) => worktrees.find((worktree) => worktree.id === worktreeId)?.branch)
          .filter((branch): branch is string => branch !== undefined));
        const integrationBranch = activeIntegrationBranches.size === 1
          ? activeIntegrationBranches.values().next().value
          : undefined;
        return Object.freeze([Object.freeze({
          id: repository.id,
          workspaceId: repository.workspace_id,
          displayName: repository.canonical_root.split("/").filter(Boolean).at(-1) ?? repository.id,
          ...(integrationBranch === undefined ? {} : { integrationBranch }),
          operatorWorktree: mapOperatorWorktree(repository, status),
          mainWorktreeProtected: true,
          ...(remote?.name === undefined ? {} : { remoteName: remote.name }),
          remoteVisibility: remote === undefined || remote.visibility === "local" ? "absent" : remote.visibility,
          trust: repository.trust_state === "trusted" ? "trusted" : "untrusted",
          state,
          worktrees: Object.freeze(worktrees.map((worktree) => mapWorktree(
            worktree,
            remotePosture,
            integrationWorktreeStates.get(worktree.id) ?? "unknown",
            integrationWorktreeIds.has(worktree.id) ? "integration" : undefined,
          ))),
        })]);
      },
      async getWorktree(id) {
        return mapWorktree(await client.request<RawWorktree>({ method: "GET", path: `/api/v1/worktrees/${id}` }));
      },
      async createAgentWorktree(repositoryId, request) {
        return mapWorktree(await client.request<RawWorktree>({
          method: "POST",
          path: `/api/v1/repositories/${repositoryId}/agent-worktrees`,
          body: {
            agent_instance_id: request.agentId,
            base_commit: request.baseCommit,
            ...(request.branchHint === undefined ? {} : { branch: request.branchHint }),
            purpose: "agent",
            writable: true,
            idempotency_key: idempotencyKey("worktree", repositoryId, request.agentId),
          },
        }));
      },
      integrate: () => unavailable(
        "git.integrate.legacy-shape",
        "Integration returns a GitIntegration projection, not a worktree; this legacy method is intentionally disabled.",
      ),
    },
    models: {
      async list() {
        const rows = await client.request<readonly RawModel[]>({ method: "GET", path: "/api/v1/models" });
        return Object.freeze(rows.map(mapModel));
      },
      async setEnabled(id, enabled) {
        return mapModel(await client.request<RawModel>({
          method: "PATCH",
          path: canonicalModelMutationPath(id),
          body: { enabled },
        }));
      },
    },
    tools: {
      async list() {
        const rows = await client.request<readonly RawTool[]>({ method: "GET", path: "/api/v1/tools" });
        return Object.freeze(rows.map(mapTool));
      },
      async setEnabled(id, enabled) {
        return mapTool(await client.request<RawTool>({
          method: "PATCH",
          path: `/api/v1/tools/${encodeURIComponent(id)}`,
          body: { enabled },
        }));
      },
    },
    processes: {
      // Still backend-gated: run-scoped execution jobs are not managed shells,
      // and the v1 API has no per-run process projection. Managed shells now
      // exist and are read through `interactiveSessions`, which is workspace
      // scoped, so the shells panel binds to that rather than to this.
      list: () => unavailable("processes.shells", "Backend-gated: the v1 API has no run-scoped process projection. Interactive managed shells are workspace scoped and are read from /api/v1/workspaces/{id}/pty/sessions."),
      requestStop: () => unavailable("processes.stop", "Backend-gated: managed process stop has no v1 route. An interactive managed shell is ended through DELETE /api/v1/workspaces/{id}/pty/sessions/{session_id}."),
      requestKill: () => unavailable("processes.kill", "Backend-gated: managed process kill has no v1 route."),
    },
    interactiveSessions: {
      async list(workspaceId) {
        const raw = await client.request<RawPtySessions>({
          method: "GET",
          path: `/api/v1/workspaces/${workspaceId}/pty/sessions`,
        });
        return Object.freeze({
          sessions: Object.freeze((raw.sessions ?? []).map(mapInteractiveSession)),
          limits: mapInteractiveSessionLimits(raw.limits),
        });
      },
      async close(workspaceId, sessionId) {
        await client.request({
          method: "DELETE",
          path: `/api/v1/workspaces/${workspaceId}/pty/sessions/${encodeURIComponent(sessionId)}`,
        });
      },
      async health() {
        const raw = await client.request<{ readonly health?: Readonly<Record<string, unknown>> }>({
          method: "GET",
          path: "/api/v1/system/pty/health",
        });
        const health = raw.health ?? {};
        return Object.freeze({
          available: health.available === true,
          blockers: Object.freeze(Array.isArray(health.blockers) ? health.blockers.filter((blocker): blocker is string => typeof blocker === "string") : []),
          activeSessions: typeof health.active_sessions === "number" ? health.active_sessions : 0,
          contentPersisted: health.content_persisted === true,
          limits: mapInteractiveSessionLimits(health.limits),
        });
      },
    },
    artifacts: {
      async list(runId) {
        const run = await client.request<RawRun>({ method: "GET", path: `/api/v1/runs/${runId}` });
        const rows = await client.request<readonly RawArtifact[]>({
          method: "GET",
          path: `/api/v1/workspaces/${run.workspace_id}/artifacts`,
          query: { run_id: runId },
        });
        return page(rows.map(mapArtifact));
      },
      get: () => unavailable("artifacts.get", "Artifact metadata has no standalone v1 route; previews stay isolated."),
    },
    workspaceFiles: {
      async list(workspaceId, path = ".") {
        const rows = await client.request<readonly RawWorkspaceFile[]>({
          method: "GET",
          path: `/api/v1/workspaces/${workspaceId}/files`,
          query: { path },
        });
        return Object.freeze(rows.map((row) => {
          const segments = row.path.split("/").filter(Boolean);
          return Object.freeze({
            path: row.path,
            name: segments.at(-1) ?? row.path,
            kind: row.kind === "directory" ? "directory" as const : "file" as const,
            depth: Math.max(0, segments.length - 1),
          });
        }));
      },
    },
    transcript: {
      async snapshot(runId, afterSequence = 0) {
        const rows = await client.request<readonly Record<string, unknown>[]>({
          method: "GET",
          path: `/api/v1/runs/${runId}/events/snapshot`,
          query: { after_sequence: afterSequence },
        });
        return Object.freeze(rows.map((row) => decodeCanonicalEvent(JSON.stringify(row))));
      },
      async workspaceSnapshot(workspaceId, afterGlobalSequence = 0) {
        const rows = await client.request<readonly Record<string, unknown>[]>({
          method: "GET",
          path: `/api/v1/workspaces/${workspaceId}/events/snapshot`,
          query: { after_global_sequence: afterGlobalSequence },
        });
        return Object.freeze(rows.map((row) => decodeCanonicalEvent(JSON.stringify(row), "workspace-global-sequence")));
      },
      async send(runId, content, options) {
        const raw = await client.request<{ readonly accepted: boolean; readonly queued_at: string }>({
          method: "POST",
          path: `/api/v1/runs/${runId}/messages`,
          // The key must cover everything the control plane fingerprints: the
          // same text sent with a different turn mode or reasoning level is a
          // different message, and reusing the key answers 409 instead.
          idempotencyKey: idempotencyKey("message", runId, `${options?.mode ?? "execute"} ${options?.reasoningEffort ?? ""} ${content}`),
          body: {
            content,
            mode: options?.mode ?? "execute",
            ...(options?.addressedAgentId === undefined ? {} : { addressed_agent_id: options.addressedAgentId }),
            // Omitted rather than nulled: the control plane reads absence as
            // "use the route's native default", and the idempotency fingerprint
            // is computed over this body.
            ...(options?.reasoningEffort === undefined ? {} : { reasoning_effort: options.reasoningEffort }),
          },
        });
        return Object.freeze({ accepted: raw.accepted, queuedAt: raw.queued_at });
      },
    },
    approvals: {
      async list(runId) {
        const rows = await client.request<readonly Record<string, unknown>[]>({
          method: "GET",
          path: "/api/v1/approvals",
          query: { run_id: runId },
        });
        return Object.freeze(rows.map(jsonRecord));
      },
      async decide(approvalId, decision, scope = "once", comment) {
        return jsonRecord(await client.request<Record<string, unknown>>({
          method: "POST",
          path: `/api/v1/approvals/${approvalId}/decision`,
          body: { decision, scope, ...(comment === undefined ? {} : { comment }) },
        }));
      },
    },
  };
  return Object.freeze(catalog);
}

function canonicalModelMutationPath(id: string): `/${string}` {
  const separator = id.indexOf(":");
  const provider = separator < 0 ? "" : id.slice(0, separator);
  const model = separator < 0 ? "" : id.slice(separator + 1);
  const modelComponents = model.split("/");
  if (!isCanonicalModelComponent(provider) || modelComponents.length === 0 || modelComponents.some((component) => !isCanonicalModelComponent(component))) {
    throw new Error(`Model id ${id} must be provider:model with canonical nonempty path components`);
  }
  return `/api/v1/models/${encodeURIComponent(provider)}/${modelComponents.map((component) => encodeURIComponent(component)).join("/")}`;
}

function isCanonicalModelComponent(component: string): boolean {
  return component !== "."
    && component !== ".."
    && /^[A-Za-z0-9._~!$&'()*+,;=:@-]+$/.test(component);
}

function unavailable(capability: string, reason: string): Promise<never> {
  return Promise.reject(new ServiceCapabilityUnavailableError(capability, reason));
}

function page<T>(items: readonly T[]): Page<T> {
  return Object.freeze({ items: Object.freeze([...items]) });
}

function mapWorkspace(raw: RawWorkspace): WorkspaceSummary {
  return Object.freeze({
    id: raw.id,
    name: raw.name,
    trust: raw.trust_state === "trusted" ? "trusted" : raw.trust_state === "untrusted" || raw.trust_state === "pending" ? "untrusted" : "restricted",
    activeRunIds: Object.freeze([]),
    // Legacy rows carry an empty evidence document; the factory treats a missing
    // flag as "not confirmed", so the projection must too.
    gitActivationConfirmed: raw.trust_evidence?.git_activation_confirmed === true,
  });
}

function mapRun(raw: RawRun): RunSummary {
  const state: RunSummary["state"] = raw.state === "created" ? "queued" : raw.state === "interrupted" ? "waiting" : raw.state === "cancel_requested" ? "cancelled" : raw.state;
  return Object.freeze({
    id: raw.id,
    workspaceId: raw.workspace_id,
    state,
    startedAt: raw.created_at,
    ...(terminalRunStates.has(raw.state) ? { finishedAt: raw.updated_at } : {}),
    // The run's authoritative route. Without it the composer's route controls
    // cannot show what the run is actually pinned to.
    ...(typeof raw.model_profile === "string" && raw.model_profile.length > 0 ? { modelProfile: raw.model_profile } : {}),
    ...(typeof raw.model_selection === "string" && raw.model_selection.length > 0 ? { modelSelection: raw.model_selection } : {}),
  });
}

function mapTask(raw: RawTask): TaskSummary {
  const state: TaskSummary["state"] = raw.state === "queued" ? "pending" : raw.state === "assigned" ? "ready" : raw.state === "cancelled" ? "failed" : raw.state;
  return Object.freeze({ id: raw.id, runId: raw.run_id, title: raw.title, state, ...(raw.assignee_agent_instance_id === null ? {} : { assigneeId: raw.assignee_agent_instance_id }), revision: raw.version });
}

function mapAgent(raw: RawAgent): AgentSummary {
  const state: AgentSummary["state"] = raw.state === "created" ? "starting" : raw.state === "running" ? "active" : raw.state === "waiting" ? "waiting" : raw.state === "failed" ? "failed" : "stopped";
  return Object.freeze({ id: raw.id, runId: raw.run_id, name: raw.name, role: raw.title, state, ...(raw.parent_agent_instance_id === null ? {} : { parentAgentId: raw.parent_agent_instance_id }) });
}

function mapSkillCatalog(rows: readonly RawSkillCatalogSummary[]): readonly SkillSummary[] {
  const counts = new Map<string, number>();
  for (const row of rows) for (const command of [row.command, ...row.aliases]) counts.set(command, (counts.get(command) ?? 0) + 1);
  return Object.freeze(rows.map((row) => mapSkillSummary(row, [row.command, ...row.aliases].some((command) => (counts.get(command) ?? 0) > 1))));
}

function mapSkillSummary(raw: RawSkillCatalogSummary, collision = false): SkillSummary {
  const command = slash(raw.command);
  return Object.freeze({
    id: raw.definition.id,
    version: raw.semantic_version,
    revision: raw.definition.version,
    command,
    title: raw.definition.title,
    description: raw.definition.description,
    aliases: Object.freeze(raw.aliases.map(slash)),
    scope: raw.definition.scope,
    status: raw.definition.status,
    executionMode: raw.execution_mode,
    provenance: jsonRecord(raw.provenance),
    contentHash: raw.content_hash,
    collision,
    enabled: raw.definition.status === "enabled",
    eligible: raw.available && raw.definition.status === "enabled",
    ...(raw.unavailable_reason === null ? {} : { unavailableReason: raw.unavailable_reason }),
    requiredCapabilities: Object.freeze([]),
  });
}

function mapSkillEntry(raw: RawSkillEntry): SkillSummary {
  return mapSkillSummary({
    definition: raw.definition,
    skill_version_id: raw.version.id,
    semantic_version: raw.version.semantic_version,
    command: raw.version.command,
    aliases: raw.version.aliases,
    execution_mode: raw.version.execution_mode,
    content_hash: raw.version.content_hash,
    provenance: raw.version.provenance,
    available: true,
    unavailable_reason: null,
  });
}

function mapSkillDefinition(raw: RawSkillDefinition): SkillDefinitionDetail {
  return Object.freeze({
    id: raw.id,
    name: raw.name,
    title: raw.title,
    description: raw.description,
    scope: raw.scope,
    ...(raw.workspace_id === null ? {} : { workspaceId: raw.workspace_id }),
    owner: raw.owner,
    status: raw.status,
    revision: raw.version,
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
  });
}

function mapSkillDetail(raw: RawSkillEntry): SkillCatalogDetail {
  return Object.freeze({
    definition: mapSkillDefinition(raw.definition),
    version: Object.freeze({
      id: raw.version.id,
      skillId: raw.version.skill_id,
      semanticVersion: raw.version.semantic_version,
      command: slash(raw.version.command),
      aliases: Object.freeze(raw.version.aliases.map(slash)),
      executionMode: raw.version.execution_mode,
      manifest: raw.version.manifest,
      compiled: Object.freeze({
        instructionText: raw.version.compiled.instruction_text,
        modules: Object.freeze({ ...raw.version.compiled.modules }),
        fileHashes: Object.freeze({ ...raw.version.compiled.file_hashes }),
        contentHash: raw.version.compiled.content_hash,
      }),
      contentHash: raw.version.content_hash,
      provenance: jsonRecord(raw.version.provenance),
      createdAt: raw.version.created_at,
    }),
  });
}

function mapSkillEvaluation(raw: RawSkillEvaluation): SkillEvaluationDetail {
  return Object.freeze({
    id: raw.id,
    skillVersionId: raw.skill_version_id,
    status: raw.status,
    result: jsonRecord(raw.result),
    evidenceRefs: Object.freeze([...raw.evidence_refs]),
    createdAt: raw.created_at,
  });
}

function mapSkillResolution(raw: RawSkillResolution): SkillResolution {
  const candidates = Object.freeze(raw.candidates.map((candidate) => mapSkillEntry(candidate.entry)));
  if (raw.selected !== null) return Object.freeze({ kind: "resolved", skill: mapSkillEntry(raw.selected.entry), candidates });
  if (raw.collision) return Object.freeze({ kind: "ambiguous", candidates, reason: "Multiple enabled Skills resolve this command." });
  if (raw.unavailable_reasons.length > 0) return Object.freeze({ kind: "unavailable", candidates, reason: raw.unavailable_reasons.join(" · ") });
  return Object.freeze({ kind: "not-found", candidates, reason: `No Skill resolves ${raw.command}.` });
}

function mapHook(raw: RawHook): HookSummary {
  return Object.freeze({
    id: raw.id,
    version: raw.manifest.version,
    title: raw.title,
    lifecyclePoint: raw.manifest.lifecycle_point,
    kind: raw.manifest.kind,
    scope: raw.scope,
    status: raw.status,
    enabled: raw.status === "enabled",
    order: raw.manifest.priority ?? 100,
    orderingClass: raw.ordering_class,
    trust: raw.trust_class,
    failurePolicy: raw.manifest.failure_policy,
    executionMode: raw.manifest.execution.mode,
    timeoutMs: raw.manifest.execution.timeout_ms ?? 2_000,
    revision: raw.revision,
    provenance: jsonRecord(raw.manifest.provenance ?? {}),
  });
}

function mapHookRecord(raw: RawHook): HookRecordDetail {
  return Object.freeze({
    id: raw.id,
    name: raw.name,
    title: raw.title,
    scope: raw.scope,
    ...(raw.workspace_id === null ? {} : { workspaceId: raw.workspace_id }),
    status: raw.status,
    orderingClass: raw.ordering_class,
    trustClass: raw.trust_class,
    revision: raw.revision,
    versionId: raw.version_id,
    manifest: raw.manifest,
    contentHash: raw.content_hash,
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
  });
}

function mapHookExecutionResult(raw: RawHookResult): HookExecutionResultDetail {
  return Object.freeze({
    decision: raw.decision,
    patch: Object.freeze(raw.patch.map(jsonRecord)),
    annotations: jsonRecord(raw.annotations),
    messages: Object.freeze([...raw.messages]),
    artifactRefs: Object.freeze([...raw.artifact_refs]),
    reason: raw.reason,
    evidenceRefs: Object.freeze([...raw.evidence_refs]),
    ...(raw.approval_id === null ? {} : { approvalId: raw.approval_id }),
  });
}

function mapHookInvocation(raw: RawHookInvocation): HookInvocationSummary {
  const status: HookInvocationSummary["status"] = raw.state === "requested" ? "pending" : raw.state === "started" || raw.state === "running" ? "running" : raw.state === "awaiting_approval" ? "approval-required" : raw.state === "completed" ? "succeeded" : raw.state === "timed_out" ? "timed-out" : raw.state === "skipped" ? "skipped" : "failed";
  const terminal = status === "succeeded" || status === "failed" || status === "timed-out" || status === "skipped";
  return Object.freeze({
    id: raw.id,
    hookId: raw.hook_id,
    hookVersionId: raw.hook_version_id,
    workspaceId: raw.workspace_id,
    ...(raw.run_id === null ? {} : { runId: raw.run_id }),
    lifecyclePoint: raw.lifecycle_point,
    status,
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
    ...(raw.state === "started" || raw.state === "running" ? { startedAt: raw.updated_at } : {}),
    ...(terminal ? { finishedAt: raw.updated_at } : {}),
    ...(raw.decision === null ? {} : { decision: raw.decision }),
    ...(raw.approval_id === null ? {} : { approvalId: raw.approval_id }),
    ...(raw.error === null ? {} : { error: raw.error }),
    recursionDepth: raw.recursion_depth,
    correlationId: raw.correlation_id,
  });
}

function mapWorktree(
  raw: RawWorktree,
  privateRemote: WorktreeSummary["privateRemote"] = "unavailable",
  workingTree: WorktreeSummary["workingTree"] = "unknown",
  purpose?: WorktreeSummary["purpose"],
): WorktreeSummary {
  return Object.freeze({
    id: raw.id,
    repositoryId: raw.repository_id,
    ...(raw.agent_instance_id === null ? {} : { agentId: raw.agent_instance_id }),
    branch: raw.branch,
    baseCommit: raw.base_commit,
    headCommit: raw.current_commit,
    state: raw.state,
    workingTree,
    purpose: purpose ?? (raw.agent_instance_id === null ? raw.writable ? "integration" : "reviewer" : raw.writable ? "agent" : "reviewer"),
    writable: raw.writable,
    privateRemote,
  });
}

function mapOperatorWorktree(
  repository: RawRepository,
  status: RawGitStatus,
): NonNullable<RepositorySummary["operatorWorktree"]> {
  const conflicted = status.entries.some(isConflictedGitEntry);
  const headCommit = status.branch?.oid ?? repository.head_commit ?? undefined;
  return Object.freeze({
    ...(status.branch?.head === null || status.branch?.head === undefined ? {} : { branch: status.branch.head }),
    ...(headCommit === undefined ? {} : { headCommit }),
    workingTree: !status.repository ? "unknown" : conflicted ? "conflicted" : status.clean ? "clean" : "dirty",
    protection: "protected",
    authority: "operator-only",
  });
}

function integrationWorktreeId(integration: RawIntegration): string | undefined {
  const value = integration.conflict_refs?.worktree_id;
  return typeof value === "string" && value.trim() ? value : undefined;
}

function isConflictedGitEntry(entry: RawGitStatus["entries"][number]): boolean {
  return entry.kind === "unmerged" || entry.kind === "conflicted";
}

/**
 * Projects a catalog route with the facts the composer's route controls need:
 * which logical profiles the route serves, whether it is currently selectable,
 * and the exact native reasoning levels it advertises. Reasoning metadata is
 * server-owned and route-specific — offering a level the route does not name
 * produces a 422, so an unadvertised control projects as an empty list rather
 * than a guess.
 */
function mapModel(raw: RawModel): ModelSummary {
  const model = typeof raw.model === "string" ? raw.model : "";
  const metadata = isRawRecord(raw.metadata) ? raw.metadata : {};
  const reasoningControl = typeof metadata.reasoning_control === "string" && metadata.reasoning_control.length > 0 ? metadata.reasoning_control : undefined;
  const capabilities = boundedStringList(raw.capabilities);
  const reasoningEfforts = reasoningControl === undefined || !capabilities.includes("reasoning")
    ? Object.freeze([])
    : Object.freeze(boundedStringList(metadata.reasoning_efforts).filter(isReasoningEffort));
  return Object.freeze({
    id: `${raw.provider}:${model}`,
    provider: raw.provider,
    model,
    displayName: model,
    enabled: raw.enabled !== false,
    healthy: raw.healthy !== false,
    profiles: boundedStringList(raw.profiles),
    capabilities,
    ...(reasoningControl === undefined ? {} : { reasoningControl }),
    reasoningEfforts,
  });
}

function isReasoningEffort(value: string): value is ReasoningEffort {
  return (REASONING_EFFORTS as readonly string[]).includes(value);
}

function boundedStringList(value: unknown): readonly string[] {
  if (!Array.isArray(value)) return Object.freeze([]);
  return Object.freeze([...new Set(value.filter((item): item is string => typeof item === "string" && item.length > 0 && item.length <= 200))]);
}

function isRawRecord(value: unknown): value is Readonly<Record<string, unknown>> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function mapTool(raw: RawTool): ToolSummary {
  const id = raw.name ?? raw.id ?? "unknown-tool";
  return Object.freeze({ id, displayName: raw.title ?? raw.display_name ?? id, enabled: raw.enabled ?? true, requiredCapabilities: Object.freeze(raw.required_capabilities ?? []) });
}

/**
 * Structural session state only. The control plane never emits terminal content
 * on this route by construction, and nothing here would carry it if it did.
 */
function mapInteractiveSession(raw: RawPtySession): InteractiveSessionSummary {
  return Object.freeze({
    sessionId: raw.session_id,
    executionId: raw.execution_id,
    workspaceId: raw.workspace_id,
    ...(typeof raw.run_id === "string" ? { runId: raw.run_id } : {}),
    ...(typeof raw.agent_instance_id === "string" ? { agentInstanceId: raw.agent_instance_id } : {}),
    container: raw.container,
    image: raw.image,
    ...(typeof raw.image_id === "string" ? { imageId: raw.image_id } : {}),
    shell: raw.shell,
    access: raw.access === "read_only" ? "read_only" : "read_write",
    cols: raw.cols,
    rows: raw.rows,
    state: raw.state === "opening" || raw.state === "closing" || raw.state === "closed" ? raw.state : "running",
    ...(typeof raw.reason === "string" ? { reason: raw.reason } : {}),
    ...(typeof raw.exit_code === "number" ? { exitCode: raw.exit_code } : {}),
    bytesIn: raw.bytes_in,
    bytesOut: raw.bytes_out,
    outputFrames: raw.output_frames,
    resizes: raw.resizes,
    openedAt: raw.opened_at,
    ...(typeof raw.closed_at === "string" ? { closedAt: raw.closed_at } : {}),
  });
}

function mapArtifact(raw: RawArtifact): ArtifactSummary {
  return Object.freeze({ id: raw.id, runId: raw.run_id ?? "", name: raw.name, mediaType: raw.media_type, sizeBytes: raw.size_bytes, createdAt: raw.created_at });
}

function slash(value: string): `/${string}` {
  return (value.startsWith("/") ? value : `/${value}`) as `/${string}`;
}

function jsonRecord(value: Readonly<Record<string, unknown>>): Readonly<Record<string, JsonValue>> {
  return value as Readonly<Record<string, JsonValue>>;
}

function skillCreateBody(input: {
  readonly workspaceId: string;
  readonly runId?: string;
  readonly package: unknown;
}): JsonValue {
  return {
    workspace_id: input.workspaceId,
    ...(input.runId === undefined ? {} : { run_id: input.runId }),
    package: input.package as JsonValue,
  };
}

function skillVersionCreateBody(input: SkillVersionCreateInput): JsonValue {
  return {
    workspace_id: input.workspaceId,
    ...(input.runId === undefined ? {} : { run_id: input.runId }),
    package: input.package as unknown as JsonValue,
    expected_version: input.expectedRevision,
  };
}

function skillLifecycleBody(input: SkillLifecycleInput): JsonValue {
  return {
    workspace_id: input.workspaceId,
    ...(input.runId === undefined ? {} : { run_id: input.runId }),
    expected_version: input.expectedRevision,
  };
}

function hookContextBody(context: HookInvocationContextInput): JsonValue {
  return {
    workspace_id: context.workspaceId,
    payload: context.payload,
    ...(context.runId === undefined ? {} : { run_id: context.runId }),
    ...(context.turnId === undefined ? {} : { turn_id: context.turnId }),
    ...(context.taskId === undefined ? {} : { task_id: context.taskId }),
    ...(context.agentInstanceId === undefined ? {} : { agent_instance_id: context.agentInstanceId }),
    actor_type: context.actorType ?? "operator",
    actor_id: context.actorId ?? "user_local",
    correlation_id: context.correlationId,
    ...(context.causationId === undefined ? {} : { causation_id: context.causationId }),
    effective_capabilities: context.effectiveCapabilities ?? [],
  };
}

function requireUserActionKey(value: string): string {
  const key = value.trim();
  if (key.length < 8 || key.length > 256) throw new Error("User action idempotency key must contain 8-256 characters");
  return key;
}

function idempotencyKey(operation: string, scope: string, value: string): string {
  let hash = 2166136261;
  for (const character of `${operation}:${scope}:${value}`) {
    hash ^= character.charCodeAt(0);
    hash = Math.imul(hash, 16777619);
  }
  return `desktop-${operation}-${(hash >>> 0).toString(16).padStart(8, "0")}`;
}

function freshIdempotencyKey(operation: string): string {
  return `desktop-${operation}-${globalThis.crypto.randomUUID()}`;
}

const terminalRunStates = new Set(["completed", "failed", "cancelled"]);
const deniedSkillStates = new Set(["denied", "failed", "cancelled", "timed_out"]);

interface RawWorkspace { id: string; name: string; trust_state: "untrusted" | "pending" | "trusted" | "blocked"; trust_evidence?: Readonly<Record<string, unknown>> | null; }
interface RawRun { id: string; workspace_id: string; state: "created" | "running" | "interrupted" | "completed" | "failed" | "cancel_requested" | "cancelled"; created_at: string; updated_at: string; model_profile?: string | null; model_selection?: string | null; }
interface RawTask { id: string; run_id: string; title: string; state: "queued" | "assigned" | "running" | "blocked" | "completed" | "failed" | "cancelled"; assignee_agent_instance_id: string | null; version: number; }
interface RawAgent { id: string; run_id: string; name: string; title: string; state: "created" | "running" | "waiting" | "completed" | "failed" | "cancelled" | "expired"; parent_agent_instance_id: string | null; }
interface RawSkillDefinition { id: string; name: string; title: string; description: string; scope: "system" | "user" | "workspace" | "run"; workspace_id: string | null; owner: string; status: "draft" | "enabled" | "disabled" | "deprecated"; version: number; created_at: string; updated_at: string; }
interface RawSkillCatalogSummary { definition: RawSkillDefinition; skill_version_id: string; semantic_version: string; command: string; aliases: string[]; execution_mode: "inline" | "delegate" | "workflow"; content_hash: string; provenance: Record<string, unknown>; available: boolean; unavailable_reason: string | null; }
interface RawSkillVersion { id: string; skill_id: string; semantic_version: string; command: string; aliases: string[]; execution_mode: "inline" | "delegate" | "workflow"; manifest: import("@punty/app-contracts").SkillManifestDocument; compiled: { instruction_text: string; modules: Record<string, string>; file_hashes: Record<string, string>; content_hash: string }; content_hash: string; provenance: Record<string, unknown>; created_at: string; }
interface RawSkillEntry { definition: RawSkillDefinition; version: RawSkillVersion; }
interface RawSkillCandidate { entry: RawSkillEntry; matched_name: string; matched_alias: boolean; }
interface RawSkillResolution { command: string; arguments_text: string; selected: RawSkillCandidate | null; candidates: RawSkillCandidate[]; collision: boolean; unavailable_reasons: string[]; }
interface RawSkillInvocation { id: string; skill_id: string; skill_version_id: string; correlation_id: string; state: string; }
interface RawSkillEvaluation { id: string; skill_version_id: string; status: "running" | "passed" | "failed"; result: Record<string, unknown>; evidence_refs: string[]; created_at: string; }
interface RawSkillDelete { skill_id: string; deleted: boolean; definition: RawSkillDefinition | null; }
interface RawHook { id: string; name: string; title: string; scope: "system" | "user" | "workspace"; workspace_id: string | null; status: "draft" | "enabled" | "disabled" | "deprecated"; ordering_class: string; trust_class: string; revision: number; version_id: string; manifest: HookManifestDocument; content_hash: string; created_at: string; updated_at: string; }
interface RawHookResult { decision: "continue" | "deny" | "approval_required" | "retry"; patch: Record<string, unknown>[]; annotations: Record<string, unknown>; messages: string[]; artifact_refs: string[]; reason: string; evidence_refs: string[]; approval_id: string | null; }
interface RawHookInvocation { id: string; hook_id: string; hook_version_id: string; workspace_id: string; run_id: string | null; lifecycle_point: HookLifecyclePoint; state: string; decision: string | null; approval_id: string | null; error: string | null; correlation_id: string; recursion_depth: number; created_at: string; updated_at: string; }
interface RawWorktree { id: string; repository_id: string; agent_instance_id: string | null; branch: string; base_commit: string; current_commit: string; state: WorktreeSummary["state"]; writable: boolean; }
interface RawModel { provider: string; model?: string; enabled?: boolean; healthy?: boolean; profiles?: unknown; capabilities?: unknown; metadata?: unknown; }
interface RawTool { id?: string; name?: string; title?: string; display_name?: string; enabled?: boolean; required_capabilities?: string[]; }
interface RawArtifact { id: string; run_id: string | null; name: string; media_type: string; size_bytes: number; created_at: string; }
interface RawPtySession { session_id: string; execution_id: string; workspace_id: string; run_id: string | null; agent_instance_id: string | null; container: string; image: string; image_id: string | null; shell: string; access: string; cols: number; rows: number; state: string; reason: string | null; exit_code: number | null; bytes_in: number; bytes_out: number; input_frames: number; output_frames: number; resizes: number; opened_at: string; closed_at: string | null; }
interface RawPtySessions { sessions: readonly RawPtySession[]; limits: Readonly<Record<string, unknown>>; }
interface RawWorkspaceFile { path: string; kind: "file" | "directory" | "symlink"; size_bytes: number; modified_ns: number; }
interface RawGitStatus { workspace_id: string; repository: boolean; clean: boolean; branch: { head: string | null; oid?: string | null; ahead: number; behind: number } | null; entries: readonly { path: string; kind: string }[]; }
interface RawRepository { id: string; workspace_id: string; canonical_root: string; default_branch: string; head_commit: string | null; remote_name: string | null; remote_visibility: "local" | "private" | "public" | "unknown"; trust_state: "untrusted" | "trusted"; status: "initializing" | "active" | "blocked" | "recovery_required"; }
interface RawRemote { name: string; visibility: "local" | "private" | "public" | "unknown"; }
interface RawIntegration { state: "preparing" | "integrating" | "conflicted" | "ready" | "verified" | "promoted" | "aborted" | "blocked"; conflict_refs?: Readonly<Record<string, unknown>>; promotion_target: string | null; }
