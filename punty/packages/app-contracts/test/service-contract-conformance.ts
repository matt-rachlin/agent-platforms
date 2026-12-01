import assert from "node:assert/strict";
import { describe, test } from "node:test";

import type { ServiceCatalog } from "../src/index.ts";

export interface ServiceContractConformanceSubject {
  readonly kind: "browser" | "electron";
  readonly services: ServiceCatalog;
}

export interface ServiceContractConformanceBackend {
  readonly fetch: typeof fetch;
  readonly requests: readonly Request[];
}

export type ServiceContractConformanceFactory = (
  backend: ServiceContractConformanceBackend,
) => ServiceContractConformanceSubject | Promise<ServiceContractConformanceSubject>;

/**
 * Shared black-box contract suite for every application data-plane adapter.
 * The suite owns the wire fixture so adapters cannot weaken or reinterpret the
 * expected operation, projection, and failure semantics in platform-local tests.
 */
export function defineServiceContractConformanceSuite(
  adapterKind: ServiceContractConformanceSubject["kind"],
  createSubject: ServiceContractConformanceFactory,
): void {
  describe(`${adapterKind} shared service contract`, () => {
    test("exposes the complete catalog and normalizes authoritative metadata", async () => {
      const backend = createBackend();
      const subject = await createSubject(backend);

      assert.equal(subject.kind, adapterKind);
      assert.deepEqual(Object.keys(subject.services).sort(), EXPECTED_SERVICE_KEYS);
      const workspaces = await subject.services.workspaces.list();
      const repositories = await subject.services.gitWorkspaces.listRepositories("workspace-1");

      assert.deepEqual(workspaces, {
        items: [
          { id: "workspace-1", name: "Lumen Slate", trust: "trusted", activeRunIds: [], gitActivationConfirmed: true },
          { id: "workspace-legacy", name: "Legacy", trust: "trusted", activeRunIds: [], gitActivationConfirmed: false },
        ],
      });
      assert.deepEqual(repositories, [{
        id: "repository-1",
        workspaceId: "workspace-1",
        displayName: "lumen-slate",
        integrationBranch: "ah/integration/run-1",
        operatorWorktree: {
          branch: "main",
          headCommit: "main123",
          workingTree: "dirty",
          protection: "protected",
          authority: "operator-only",
        },
        mainWorktreeProtected: true,
        remoteName: "origin",
        remoteVisibility: "private",
        trust: "trusted",
        state: "ready",
        worktrees: [{
          id: "worktree-integration",
          repositoryId: "repository-1",
          branch: "ah/integration/run-1",
          baseCommit: "main123",
          headCommit: "integration456",
          state: "active",
          workingTree: "unknown",
          purpose: "integration",
          writable: true,
          privateRemote: "healthy",
        }],
      }]);
      assert.equal(Object.isFrozen(workspaces), true);
      assert.equal(Object.isFrozen(workspaces.items), true);
      assert.equal(Object.isFrozen(repositories[0]?.operatorWorktree), true);
      assert.equal(Object.isFrozen(repositories[0]?.worktrees), true);
    });

    test("preserves supported write results, request metadata, and one-shot approval scope", async () => {
      const backend = createBackend();
      const subject = await createSubject(backend);

      const message = await subject.services.transcript.send("run-1", "Run focused checks", { mode: "review" });
      const approval = await subject.services.approvals.decide("approval-1", "approve");

      assert.deepEqual(message, { accepted: true, queuedAt: "2026-08-11T15:04:00Z" });
      assert.deepEqual(approval, { id: "approval-1", state: "approved", decision_scope: "once" });
      const messageRequest = backend.requests.find((request) => new URL(request.url).pathname === "/api/v1/runs/run-1/messages");
      const approvalRequest = backend.requests.find((request) => new URL(request.url).pathname === "/api/v1/approvals/approval-1/decision");
      assert.ok(messageRequest);
      assert.ok(approvalRequest);
      assert.match(messageRequest.headers.get("idempotency-key") ?? "", /^desktop-message-[0-9a-f]{8}$/);
      assert.deepEqual(await messageRequest.clone().json(), { content: "Run focused checks", mode: "review" });
      assert.deepEqual(await approvalRequest.clone().json(), { decision: "approve", scope: "once" });
    });

    test("projects catalog routes with their profiles and native reasoning facts", async () => {
      const subject = await createSubject(createBackend());

      const models = await subject.services.models.list("workspace-1");

      assert.deepEqual(models, [
        {
          id: "ollama:qwen3:8b",
          provider: "ollama",
          model: "qwen3:8b",
          displayName: "qwen3:8b",
          enabled: true,
          healthy: true,
          profiles: ["logical/reasoning-large", "logical/general"],
          capabilities: ["tools", "reasoning"],
          reasoningControl: "ollama_think",
          reasoningEfforts: ["none", "enabled"],
        },
        {
          // Reasoning metadata without the `reasoning` capability is not a
          // usable control, so no level may be offered for this route.
          id: "openai-compatible:configured-by-operator",
          provider: "openai-compatible",
          model: "configured-by-operator",
          displayName: "configured-by-operator",
          enabled: false,
          healthy: false,
          profiles: ["logical/general"],
          capabilities: ["tools"],
          reasoningControl: "openai_reasoning_effort",
          reasoningEfforts: [],
        },
      ]);
    });

    test("repoints a run route with the profile and the exact selection in their own fields", async () => {
      const backend = createBackend();
      const subject = await createSubject(backend);

      const pinned = await subject.services.runs.updateRoute("run-1", {
        modelProfile: "logical/reasoning-large",
        modelSelection: "ollama:qwen3:8b",
      });
      const automatic = await subject.services.runs.updateRoute("run-1", { modelProfile: "logical/general" });

      assert.deepEqual(pinned, {
        id: "run-1",
        workspaceId: "workspace-1",
        state: "running",
        startedAt: "2026-08-11T15:00:00Z",
        modelProfile: "logical/reasoning-large",
        modelSelection: "ollama:qwen3:8b",
      });
      assert.equal(automatic.modelSelection, undefined);
      const updates = backend.requests.filter((request) => request.method === "PATCH" && new URL(request.url).pathname === "/api/v1/runs/run-1");
      assert.equal(updates.length, 2);
      assert.deepEqual(await updates[0]?.clone().json(), {
        model_profile: "logical/reasoning-large",
        model_selection: "ollama:qwen3:8b",
      });
      assert.deepEqual(await updates[1]?.clone().json(), { model_profile: "logical/general", model_selection: null });
    });

    test("refuses the profile/selection inversion before it reaches the control plane", async () => {
      const backend = createBackend();
      const subject = await createSubject(backend);

      // The classic error against this API: an exact `provider:model` route
      // passed where a logical profile belongs.
      await assert.rejects(
        () => subject.services.runs.updateRoute("run-1", { modelProfile: "ollama:qwen3:8b" }),
        /model_profile takes a logical profile/,
      );
      await assert.rejects(
        () => subject.services.runs.updateRoute("run-1", { modelProfile: "logical/general", modelSelection: "qwen3-8b" }),
        /exact provider:model route/,
      );
      assert.deepEqual(backend.requests.filter((request) => request.method === "PATCH"), []);
    });

    test("surfaces the control plane's typed refusal of an unserved route", async () => {
      const subject = await createSubject(createBackend());

      await assert.rejects(
        () => subject.services.runs.updateRoute("run-unserved", { modelProfile: "logical/vision" }),
        (error: unknown) => isRecord(error)
          && error.status === 422
          && error.code === "invalid_request"
          && error.message === "Unknown or unavailable model profile: logical/vision",
      );
    });

    test("carries a per-message native reasoning level only when one is chosen", async () => {
      const backend = createBackend();
      const subject = await createSubject(backend);

      await subject.services.transcript.send("run-1", "Think harder", { mode: "plan", reasoningEffort: "enabled" });

      const request = backend.requests.find((candidate) => candidate.method === "POST" && new URL(candidate.url).pathname === "/api/v1/runs/run-1/messages");
      assert.ok(request);
      assert.deepEqual(await request.clone().json(), { content: "Think harder", mode: "plan", reasoning_effort: "enabled" });
    });

    test("preserves typed backend problem semantics", async () => {
      const subject = await createSubject(createBackend());

      await assert.rejects(
        () => subject.services.workspaces.get("conflict"),
        (error: unknown) => isRecord(error)
          && error.name === "BrowserHttpError"
          && error.status === 409
          && error.code === "workspace.conflict"
          && error.message === "Workspace revision conflict"
          && isRecord(error.body)
          && error.body.code === "workspace.conflict",
      );
    });

    test("projects interactive managed shells, their limits and the sandbox health verbatim", async () => {
      const backend = createBackend();
      const subject = await createSubject(backend);

      const inventory = await subject.services.interactiveSessions.list("workspace-1");
      assert.deepEqual(inventory.sessions, [{
        sessionId: "ptysession-1",
        executionId: "exec-1",
        workspaceId: "workspace-1",
        runId: "run-1",
        container: "ah-pty-1",
        image: "localhost/punty-worker@sha256:abc",
        imageId: "sha256:abc",
        shell: "bash",
        access: "read_write",
        cols: 120,
        rows: 32,
        state: "running",
        bytesIn: 12,
        bytesOut: 4096,
        outputFrames: 7,
        resizes: 1,
        openedAt: "2026-08-12T09:00:00Z",
      }, {
        sessionId: "ptysession-2",
        executionId: "exec-2",
        workspaceId: "workspace-1",
        container: "ah-pty-2",
        image: "localhost/punty-worker@sha256:abc",
        shell: "sh",
        access: "read_only",
        cols: 80,
        rows: 24,
        state: "closed",
        // The distinct terminal reason is the operator's fact and must survive
        // the mapping intact; collapsing it into "closed" is the defect.
        reason: "idle_timeout",
        exitCode: 0,
        bytesIn: 0,
        bytesOut: 128,
        outputFrames: 2,
        resizes: 0,
        openedAt: "2026-08-12T08:00:00Z",
        closedAt: "2026-08-12T08:20:00Z",
      }]);
      assert.equal(inventory.limits.maxSessionsPerWorkspace, 2);
      assert.equal(inventory.limits.maxInputFrameBytes, 4096);
      assert.deepEqual(inventory.limits.shells, ["bash", "sh"]);

      const health = await subject.services.interactiveSessions.health();
      assert.deepEqual(health.blockers, ["podman_backend_unavailable"]);
      assert.equal(health.available, false);
      assert.equal(health.contentPersisted, false);
      assert.equal(health.activeSessions, 1);

      await subject.services.interactiveSessions.close("workspace-1", "ptysession-1");
      const closed = backend.requests.at(-1);
      assert.equal(closed?.method, "DELETE");
      assert.equal(new URL(closed?.url ?? "").pathname, "/api/v1/workspaces/workspace-1/pty/sessions/ptysession-1");
    });

    test("fails explicitly and consistently for unsupported service capabilities", async () => {
      const subject = await createSubject(createBackend());

      await assert.rejects(
        () => subject.services.tasks.get("task-1"),
        (error: unknown) => isRecord(error)
          && error.name === "ServiceCapabilityUnavailableError"
          && error.capability === "tasks.get"
          && typeof error.message === "string"
          && error.message.includes("no task-by-id read route"),
      );
    });
  });
}

function createBackend(): ServiceContractConformanceBackend {
  const requests: Request[] = [];
  const fetchImpl: typeof fetch = async (input, init) => {
    const request = new Request(input, init);
    requests.push(request);
    const path = new URL(request.url).pathname;
    switch (`${request.method} ${path}`) {
      case "GET /api/v1/workspaces":
        // A migrated legacy workspace carries an empty evidence document. The
        // agent factory treats that as "Git activation not confirmed", so the
        // projection must not report it as confirmed either.
        return jsonResponse([
          { id: "workspace-1", name: "Lumen Slate", trust_state: "trusted", trust_evidence: { source: "harness_created", git_activation_confirmed: true } },
          { id: "workspace-legacy", name: "Legacy", trust_state: "trusted", trust_evidence: {} },
        ]);
      case "GET /api/v1/workspaces/conflict":
        return jsonResponse({ code: "workspace.conflict", detail: "Workspace revision conflict" }, 409);
      case "GET /api/v1/workspaces/workspace-1/repository":
        return jsonResponse({
          id: "repository-1",
          workspace_id: "workspace-1",
          canonical_root: "/srv/workspaces/lumen-slate",
          default_branch: "main",
          head_commit: "main123",
          remote_name: "origin",
          remote_visibility: "private",
          trust_state: "trusted",
          status: "active",
        });
      case "GET /api/v1/repositories/repository-1/worktrees":
        return jsonResponse([{
          id: "worktree-integration",
          repository_id: "repository-1",
          agent_instance_id: null,
          branch: "ah/integration/run-1",
          base_commit: "main123",
          current_commit: "integration456",
          state: "active",
          writable: true,
        }]);
      case "GET /api/v1/repositories/repository-1/remotes":
        return jsonResponse([{ name: "origin", visibility: "private" }]);
      case "GET /api/v1/repositories/repository-1/integrations":
        return jsonResponse([{
          state: "integrating",
          conflict_refs: { worktree_id: "worktree-integration" },
          promotion_target: null,
        }]);
      case "GET /api/v1/repositories/repository-1/status":
        return jsonResponse({
          workspace_id: "workspace-1",
          repository: true,
          clean: false,
          branch: { head: "main", oid: "main123", ahead: 0, behind: 0 },
          entries: [{ path: "operator-notes.md", kind: "ordinary" }],
        });
      case "GET /api/v1/models":
        return jsonResponse([
          {
            provider: "ollama",
            model: "qwen3:8b",
            profiles: ["logical/reasoning-large", "logical/general"],
            capabilities: ["tools", "reasoning"],
            enabled: true,
            healthy: true,
            metadata: { reasoning_control: "ollama_think", reasoning_efforts: ["none", "enabled"], privacy_class: "restricted" },
          },
          {
            provider: "openai-compatible",
            model: "configured-by-operator",
            profiles: ["logical/general"],
            capabilities: ["tools"],
            enabled: false,
            healthy: false,
            metadata: { reasoning_control: "openai_reasoning_effort", reasoning_efforts: ["low", "high"] },
          },
        ]);
      case "PATCH /api/v1/runs/run-1": {
        const update = await request.clone().json() as { model_profile: string; model_selection: string | null };
        return jsonResponse({
          id: "run-1",
          workspace_id: "workspace-1",
          state: "running",
          created_at: "2026-08-11T15:00:00Z",
          updated_at: "2026-08-11T15:05:00Z",
          model_profile: update.model_profile,
          model_selection: update.model_selection,
        });
      }
      case "PATCH /api/v1/runs/run-unserved":
        return jsonResponse({ code: "invalid_request", detail: "Unknown or unavailable model profile: logical/vision" }, 422);
      case "POST /api/v1/runs/run-1/messages":
        return jsonResponse({ accepted: true, queued_at: "2026-08-11T15:04:00Z" });
      case "POST /api/v1/approvals/approval-1/decision":
        return jsonResponse({ id: "approval-1", state: "approved", decision_scope: "once" });
      case "GET /api/v1/workspaces/workspace-1/pty/sessions":
        return jsonResponse({
          sessions: [
            {
              session_id: "ptysession-1", execution_id: "exec-1", workspace_id: "workspace-1", run_id: "run-1", agent_instance_id: null,
              container: "ah-pty-1", image: "localhost/punty-worker@sha256:abc", image_id: "sha256:abc", shell: "bash", access: "read_write",
              cols: 120, rows: 32, state: "running", reason: null, exit_code: null, bytes_in: 12, bytes_out: 4096, input_frames: 3,
              output_frames: 7, resizes: 1, opened_at: "2026-08-12T09:00:00Z", closed_at: null,
            },
            {
              session_id: "ptysession-2", execution_id: "exec-2", workspace_id: "workspace-1", run_id: null, agent_instance_id: null,
              container: "ah-pty-2", image: "localhost/punty-worker@sha256:abc", image_id: null, shell: "sh", access: "read_only",
              cols: 80, rows: 24, state: "closed", reason: "idle_timeout", exit_code: 0, bytes_in: 0, bytes_out: 128, input_frames: 0,
              output_frames: 2, resizes: 0, opened_at: "2026-08-12T08:00:00Z", closed_at: "2026-08-12T08:20:00Z",
            },
          ],
          limits: {
            max_sessions: 4, max_sessions_per_workspace: 2, idle_timeout_seconds: 900, max_session_seconds: 3600,
            max_output_bytes: 8388608, max_output_bytes_per_second: 524288, max_input_bytes: 1048576, max_input_frame_bytes: 4096,
            max_cols: 500, max_rows: 200, memory_mb: 512, pids: 128, cpu: 1.0, shells: ["bash", "sh"], protocol: "harness.pty.v1",
          },
        });
      case "DELETE /api/v1/workspaces/workspace-1/pty/sessions/ptysession-1":
        return new Response(null, { status: 204 });
      case "GET /api/v1/system/pty/health":
        return jsonResponse({
          health: {
            available: false,
            blockers: ["podman_backend_unavailable"],
            active_sessions: 1,
            backend: { backend: "podman", configured: false },
            content_persisted: false,
            limits: { max_sessions: 4, max_sessions_per_workspace: 2, max_input_frame_bytes: 4096, shells: ["bash", "sh"], protocol: "harness.pty.v1" },
          },
        });
      default:
        return jsonResponse({ code: "conformance.unexpected-route", detail: `${request.method} ${path}` }, 404);
    }
  };
  return Object.freeze({ fetch: fetchImpl, requests });
}

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

const EXPECTED_SERVICE_KEYS = Object.freeze([
  "agents",
  "approvals",
  "artifacts",
  "gitWorkspaces",
  "hooks",
  "interactiveSessions",
  "models",
  "processes",
  "runs",
  "skills",
  "tasks",
  "tools",
  "transcript",
  "workspaceFiles",
  "workspaces",
]);
