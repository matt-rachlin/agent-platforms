import assert from "node:assert/strict";
import test from "node:test";

import type { HookManifestDocument, ServiceCatalog, SkillManifestDocument } from "../../app-contracts/src/index.ts";
import { defineServiceContractConformanceSuite } from "../../app-contracts/test/service-contract-conformance.ts";
import {
  ServiceCapabilityUnavailableError,
  createPuntyServiceClientFactory,
  createBrowserPlatform,
  decodeCanonicalEvent,
  type BrowserHttpClient,
  type BrowserHttpRequest,
  type EventSourceLike,
} from "../src/index.ts";

defineServiceContractConformanceSuite("browser", (backend) => {
  const platform = createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    fetchImpl: backend.fetch,
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: createPuntyServiceClientFactory(),
  });
  return Object.freeze({ kind: platform.kind, services: platform.services });
});

test("snake_case workspace events normalize global cursors, aggregates, and backend actor types", () => {
  const event = decodeCanonicalEvent(
    JSON.stringify({
      event_id: "event-42",
      event_kind: "skill.invocation_started",
      event_version: 1,
      sequence: 7,
      global_sequence: 42,
      occurred_at: "2026-08-11T15:00:00Z",
      workspace_id: "workspace-1",
      run_id: "run-1",
      aggregate: { type: "skill_invocation", id: "invocation-1" },
      actor: { type: "tool", id: "skill-runtime" },
      correlation_id: "correlation-1",
      causation_id: "event-41",
      payload: { state: "running" },
      metadata: { source: "journal" },
      previous_hash: null,
      event_hash: "hash-42",
    }),
    "workspace-global-sequence",
  );

  assert.equal(event.eventId, "event-42");
  assert.equal(event.eventType, "skill.invocation_started");
  assert.equal(event.cursor, "42");
  assert.deepEqual(event.actor, { type: "service", id: "skill-runtime" });
  assert.deepEqual(event.resource, { projection: "skills.catalog", id: "invocation-1" });
  assert.equal(event.workspaceId, "workspace-1");
  assert.equal(event.runId, "run-1");
  assert.equal(event.causationId, "event-41");
  assert.deepEqual(event.evidence, { metadata: { source: "journal" } });
  assert.deepEqual(event.payload, { state: "running" });

  for (const [wireType, normalizedType] of [
    ["provider", "service"],
    ["worker", "agent"],
  ] as const) {
    const normalized = decodeCanonicalEvent(JSON.stringify({
      event_id: `event-${wireType}`,
      event_kind: `${wireType}.health_changed`,
      sequence: 9,
      global_sequence: 51,
      occurred_at: "2026-08-11T15:01:00Z",
      aggregate: { type: wireType, id: `${wireType}-1` },
      actor: { type: wireType, id: `${wireType}-1` },
      correlation_id: `correlation-${wireType}`,
      payload: {},
      metadata: {},
    }));
    assert.equal(normalized.cursor, "9");
    assert.deepEqual(normalized.actor, { type: normalizedType, id: `${wireType}-1` });
  }
});

test("workspace SSE reconnects from the last global_sequence cursor", async () => {
  const urls: string[] = [];
  const sources: EventSourceLike[] = [];
  const platform = createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    eventsPath: "/api/v1/workspaces/workspace-1/events",
    eventSourceFactory(url) {
      urls.push(url);
      const source = fakeEventSource();
      sources.push(source);
      return source;
    },
    serviceClientFactory: {
      create: () => ({}) as ServiceCatalog,
    },
  });

  const observed: string[] = [];
  const unsubscribe = platform.events.subscribe([], (event) => observed.push(event.cursor));
  const disconnect = platform.connect();

  assert.equal(new URL(urls[0]!).pathname, "/api/v1/workspaces/workspace-1/events");
  assert.equal(new URL(urls[0]!).search, "");
  sources[0]!.onmessage?.({
    data: JSON.stringify({
      event_id: "event-17",
      event_kind: "workspace.updated",
      sequence: 3,
      global_sequence: 17,
      occurred_at: "2026-08-11T15:02:00Z",
      workspace_id: "workspace-1",
      aggregate: { type: "workspace", id: "workspace-1" },
      actor: { type: "worker", id: "projection-worker" },
      correlation_id: "correlation-17",
      payload: {},
      metadata: {},
    }),
  } as MessageEvent<string>);
  sources[0]!.onerror?.({} as Event);

  await new Promise((resolve) => setTimeout(resolve, 800));
  assert.deepEqual(observed, ["17"]);
  assert.equal(urls.length, 2);
  assert.equal(new URL(urls[1]!).searchParams.get("after_global_sequence"), "17");
  assert.equal(new URL(urls[1]!).searchParams.has("after_sequence"), false);

  unsubscribe();
  disconnect();
});

test("live Skills resolve and invoke use exact v1 routes and Idempotency-Key headers", async () => {
  const requests: Request[] = [];
  const skillEntry = {
    definition: {
      id: "skill-review",
      title: "Review changes",
      description: "Review a linked worktree",
      scope: "workspace",
      status: "enabled",
    },
    version: {
      id: "skill-version-3",
      semantic_version: "3.2.1",
      command: "review",
      aliases: ["inspect"],
      execution_mode: "delegate",
      content_hash: "sha256:skill",
      provenance: { source: "workspace" },
    },
  };
  const platform = createBrowserPlatform({
    apiBaseUrl: "https://harness.example.test/",
    fetchImpl: async (input, init) => {
      const request = new Request(input, init);
      requests.push(request);
      const pathname = new URL(request.url).pathname;
      if (pathname === "/api/v1/skills/resolve") {
        const candidate = { entry: skillEntry, matched_name: "/review", matched_alias: false };
        return jsonResponse({
          command: "/review",
          arguments_text: "src",
          selected: candidate,
          candidates: [candidate],
          collision: false,
          unavailable_reasons: [],
        });
      }
      if (pathname === "/api/v1/skills/invoke") {
        return jsonResponse({
          id: "invocation-1",
          skill_id: "skill-review",
          skill_version_id: "skill-version-3",
          correlation_id: "correlation-invoke",
          state: "approval_required",
        });
      }
      return jsonResponse({ code: "test.unexpected-route", detail: pathname }, 404);
    },
    eventSourceFactory: () => fakeEventSource(),
    serviceClientFactory: createPuntyServiceClientFactory(),
  });

  const resolution = await platform.services.skills.resolve("workspace-1", "/review src");
  const invocation = await platform.services.skills.invoke("workspace-1", "skill-review", { path: "src" });

  assert.equal(resolution.kind, "resolved");
  assert.equal(resolution.skill?.command, "/review");
  assert.equal(invocation.status, "approval-required");
  assert.deepEqual(
    requests.map((request) => [request.method, new URL(request.url).pathname]),
    [
      ["POST", "/api/v1/skills/resolve"],
      ["POST", "/api/v1/skills/invoke"],
    ],
  );
  assert.deepEqual(await requests[0]!.clone().json(), {
    workspace_id: "workspace-1",
    command_text: "/review src",
  });
  assert.deepEqual(await requests[1]!.clone().json(), {
    workspace_id: "workspace-1",
    skill_ref: { skill_id: "skill-review" },
    arguments: { path: "src" },
  });
  const resolveKey = requests[0]!.headers.get("idempotency-key");
  const invokeKey = requests[1]!.headers.get("idempotency-key");
  assert.match(resolveKey ?? "", /^desktop-resolve-[0-9a-f]{8}$/);
  assert.match(invokeKey ?? "", /^desktop-invoke-[0-9a-f-]{36}$/);
  assert.notEqual(resolveKey, invokeKey);
});

test("Skill management uses canonical lifecycle routes and caller-owned retry keys", async () => {
  const requests: BrowserHttpRequest[] = [];
  const manifest: SkillManifestDocument = {
    schema_version: 1,
    skill_id: "skill_workspace_review",
    name: "workspace-review",
    title: "Workspace review",
    description: "Review a linked worktree",
    version: "1.2.0",
    command: "review",
    aliases: ["audit"],
    scope: "workspace",
    owner: "user_local",
    status: "draft",
    execution: { mode: "inline" },
    instructions: { entrypoint: "instructions.md" },
    capability_policy: { required: ["workspace.read"] },
    arguments_schema: { type: "object" },
    result_schema: { type: "object" },
    provenance: { source: "workspace", trust: "operator-reviewed" },
  };
  const definition = { id: "skill_workspace_review", name: manifest.name, title: manifest.title, description: manifest.description, scope: manifest.scope, workspace_id: "workspace-1", owner: manifest.owner, status: "draft", version: 7, created_at: "2026-08-11T15:00:00Z", updated_at: "2026-08-11T15:01:00Z" } as const;
  const entry = {
    definition,
    version: { id: "skill-version-7", skill_id: definition.id, semantic_version: manifest.version, command: manifest.command, aliases: manifest.aliases, execution_mode: manifest.execution.mode, manifest, compiled: { instruction_text: "Review carefully", modules: {}, file_hashes: { "instructions.md": "a".repeat(64) }, content_hash: "b".repeat(64) }, content_hash: "b".repeat(64), provenance: manifest.provenance, created_at: "2026-08-11T15:01:00Z" },
  } as const;
  const catalog = createPuntyServiceClientFactory().create({
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      requests.push(request);
      if (request.path.endsWith("/test")) return { id: "evaluation-1", skill_version_id: entry.version.id, status: "passed", result: { passed: true }, evidence_refs: ["evidence-1"], created_at: "2026-08-11T15:02:00Z" } as T;
      if (request.method === "DELETE") return { skill_id: definition.id, deleted: true, definition: null } as T;
      if (request.path.endsWith("/enable") || request.path.endsWith("/disable") || request.path.endsWith("/deprecate")) return definition as T;
      return entry as T;
    },
  });
  const packageDocument = { manifest, files: { "instructions.md": "Review carefully" } } as const;
  const action = { idempotencyKey: "desktop-skill-create-action-1" } as const;

  await catalog.skills.get(definition.id, "workspace-1");
  await catalog.skills.create({ workspaceId: "workspace-1", package: packageDocument }, action);
  await catalog.skills.create({ workspaceId: "workspace-1", package: packageDocument }, action);
  await catalog.skills.createVersion(definition.id, { workspaceId: "workspace-1", package: packageDocument, expectedRevision: 7 }, { idempotencyKey: "desktop-skill-version-action-2" });
  await catalog.skills.setStatus(definition.id, "enabled", { workspaceId: "workspace-1", expectedRevision: 7 }, { idempotencyKey: "desktop-skill-enable-action-3" });
  await catalog.skills.setStatus(definition.id, "disabled", { workspaceId: "workspace-1", expectedRevision: 7 }, { idempotencyKey: "desktop-skill-disable-action-4" });
  await catalog.skills.setStatus(definition.id, "deprecated", { workspaceId: "workspace-1", expectedRevision: 7 }, { idempotencyKey: "desktop-skill-deprecate-action-5" });
  await catalog.skills.test(definition.id, { workspaceId: "workspace-1", suiteRef: "eval://review" }, { idempotencyKey: "desktop-skill-test-action-6" });
  await catalog.skills.delete(definition.id, { workspaceId: "workspace-1", expectedRevision: 7 }, { idempotencyKey: "desktop-skill-delete-action-7" });

  assert.deepEqual(requests.filter((request) => request.method !== "GET").map(({ method, path }) => [method, path]), [
    ["POST", "/api/v1/skills"],
    ["POST", "/api/v1/skills"],
    ["POST", `/api/v1/skills/${definition.id}/versions`],
    ["POST", `/api/v1/skills/${definition.id}/enable`],
    ["POST", `/api/v1/skills/${definition.id}/disable`],
    ["POST", `/api/v1/skills/${definition.id}/deprecate`],
    ["POST", `/api/v1/skills/${definition.id}/test`],
    ["DELETE", `/api/v1/skills/${definition.id}`],
  ]);
  assert.equal(requests[1]!.idempotencyKey, action.idempotencyKey);
  assert.equal(requests[2]!.idempotencyKey, action.idempotencyKey);
  assert.deepEqual(requests[1]!.body, { workspace_id: "workspace-1", package: packageDocument });
  assert.deepEqual(requests[3]!.body, { workspace_id: "workspace-1", package: packageDocument, expected_version: 7 });
  for (const index of [4, 5, 6, 8]) {
    assert.deepEqual(requests[index]!.body, { workspace_id: "workspace-1", expected_version: 7 });
  }
  assert.notEqual(requests[3]!.idempotencyKey, requests[1]!.idempotencyKey);
});

test("hook reorder is explicitly unavailable and performs no transport request", async () => {
  const requests: BrowserHttpRequest[] = [];
  const catalog = createPuntyServiceClientFactory().create({
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      requests.push(request);
      throw new Error("transport must not be called");
    },
  });

  await assert.rejects(
    () => catalog.hooks.reorder("workspace-1", ["hook-b", "hook-a"]),
    (error: unknown) =>
      error instanceof ServiceCapabilityUnavailableError &&
      error.capability === "hooks.reorder" &&
      error.message.includes("compiler-owned"),
  );
  assert.deepEqual(requests, []);
});

test("model mutations preserve canonical multi-component model tails", async () => {
  const requests: BrowserHttpRequest[] = [];
  const catalog = createPuntyServiceClientFactory().create({
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      requests.push(request);
      return {
        id: "openai:vendor/gpt-5",
        provider: "openai",
        display_name: "Vendor GPT-5",
        enabled: false,
      } as T;
    },
  });

  await catalog.models.setEnabled("openai:vendor/gpt-5", false);
  assert.deepEqual(requests[0], {
    method: "PATCH",
    path: "/api/v1/models/openai/vendor/gpt-5",
    body: { enabled: false },
  });
  for (const id of [
    "openai:",
    "openai:/gpt-5",
    "openai:gpt-5/",
    "openai:vendor//gpt-5",
    "openai:vendor/./gpt-5",
    "openai:vendor/../gpt-5",
    "openai:vendor%2fgpt-5",
    "openai:vendor%5cgpt-5",
    "openai:vendor\\gpt-5",
    "openai:vendor\u0000gpt-5",
  ]) {
    await assert.rejects(() => catalog.models.setEnabled(id, true), /canonical nonempty path components/);
  }
  assert.equal(requests.length, 1);
});

test("Hook mutations send canonical bodies and mandatory idempotency headers", async () => {
  const requests: BrowserHttpRequest[] = [];
  const rawHook = {
    id: "hook-1",
    title: "Guard workspace writes",
    scope: "workspace",
    status: "enabled",
    ordering_class: "policy",
    trust_class: "trusted",
    revision: 4,
    manifest: {
      version: "1.2.0",
      lifecycle_point: "tool.before_execute",
      kind: "validator",
      priority: 20,
      failure_policy: "fail_closed",
      execution: { mode: "sandboxed", timeout_ms: 2_000 },
      provenance: { source: "workspace" },
    },
  } as const;
  const catalog = createPuntyServiceClientFactory().create({
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      requests.push(request);
      return (request.path.endsWith("/enable") ? rawHook : { decision: "continue", patch: [], annotations: {}, messages: [], artifact_refs: [], reason: "", evidence_refs: [], approval_id: null }) as T;
    },
  });
  const manifest: HookManifestDocument = {
    hook_id: "hook_guard",
    name: "guard",
    title: "Guard workspace writes",
    version: "1.2.0",
    lifecycle_point: "tool.before_execute",
    kind: "validator",
    scope: "workspace",
    status: "enabled",
    execution: { mode: "sandboxed", handler_ref: "hooks/guard.py", timeout_ms: 2_000 },
    failure_policy: "fail_closed",
    input_schema: { type: "object" },
    output_schema: { type: "object" },
  };
  const context = { workspaceId: "workspace-1", payload: { path: "src/runtime.ts" }, correlationId: "correlation-user-action" } as const;
  const retry = { idempotencyKey: "desktop-hook-test-action-1" } as const;

  await catalog.hooks.setEnabled("hook-1", true, 3, { idempotencyKey: "desktop-hook-enable-action-1" });
  await catalog.hooks.test("hook-1", context, retry);
  await catalog.hooks.test("hook-1", context, retry);
  await catalog.hooks.simulate(manifest, context, { idempotencyKey: "desktop-hook-simulate-action-2" });

  assert.deepEqual(requests.map(({ method, path }) => [method, path]), [
    ["POST", "/api/v1/hooks/hook-1/enable"],
    ["POST", "/api/v1/hooks/hook-1/test"],
    ["POST", "/api/v1/hooks/hook-1/test"],
    ["POST", "/api/v1/hooks/simulate"],
  ]);
  assert.deepEqual(requests[0]!.body, { expected_revision: 3 });
  assert.equal(requests[0]!.query, undefined);
  assert.equal(requests[0]!.idempotencyKey, "desktop-hook-enable-action-1");
  assert.equal(requests[1]!.idempotencyKey, retry.idempotencyKey);
  assert.equal(requests[2]!.idempotencyKey, retry.idempotencyKey);
  assert.notEqual(requests[2]!.idempotencyKey, requests[3]!.idempotencyKey);
  assert.equal((requests[1]!.body as { correlation_id: string }).correlation_id, context.correlationId);
  assert.equal((requests[3]!.body as { context: { correlation_id: string } }).context.correlation_id, context.correlationId);
});

test("Hook get, create, version and deprecate preserve typed manifests and exact routes", async () => {
  const requests: BrowserHttpRequest[] = [];
  const manifest: HookManifestDocument = {
    hook_id: "hook_workspace_guard",
    name: "workspace-guard",
    title: "Workspace guard",
    version: "1.0.0",
    lifecycle_point: "workspace.before_open",
    kind: "validator",
    scope: "workspace",
    status: "draft",
    execution: { mode: "sandboxed", handler_ref: "hooks/guard.py", timeout_ms: 2_000 },
    failure_policy: "fail_closed",
    input_schema: { type: "object" },
    output_schema: { type: "object" },
    provenance: { source: "workspace" },
  };
  const raw = { id: manifest.hook_id, name: manifest.name, title: manifest.title, scope: manifest.scope, workspace_id: "workspace-1", status: manifest.status, ordering_class: "workspace", trust_class: "workspace-reviewed", revision: 2, version_id: "hook-version-2", manifest, content_hash: "c".repeat(64), created_at: "2026-08-11T15:00:00Z", updated_at: "2026-08-11T15:01:00Z" } as const;
  const catalog = createPuntyServiceClientFactory().create({ async request<T>(request: BrowserHttpRequest): Promise<T> { requests.push(request); return raw as T; } });

  await catalog.hooks.get(manifest.hook_id);
  await catalog.hooks.create("workspace-1", manifest, { idempotencyKey: "desktop-hook-create-action-1" });
  await catalog.hooks.createVersion(manifest.hook_id, { ...manifest, version: "1.1.0" }, 2, { idempotencyKey: "desktop-hook-version-action-2" });
  await catalog.hooks.deprecate(manifest.hook_id, 2, { idempotencyKey: "desktop-hook-deprecate-action-3" });

  assert.deepEqual(requests.map(({ method, path }) => [method, path]), [
    ["GET", `/api/v1/hooks/${manifest.hook_id}`],
    ["POST", "/api/v1/hooks"],
    ["POST", `/api/v1/hooks/${manifest.hook_id}/versions`],
    ["DELETE", `/api/v1/hooks/${manifest.hook_id}`],
  ]);
  assert.deepEqual(requests[1]!.query, { workspace_id: "workspace-1" });
  assert.deepEqual(requests[2]!.query, { expected_revision: 2 });
  assert.deepEqual(requests[3]!.body, { expected_revision: 2 });
});

test("Hook invocation history preserves pinned versions and canonical nonterminal states", async () => {
  const states = ["requested", "started", "awaiting_approval", "completed", "failed"] as const;
  const catalog = createPuntyServiceClientFactory().create({
    async request<T>(): Promise<T> {
      return states.map((state, index) => ({
        id: `hookinv-${index}`,
        hook_id: "hook-1",
        hook_version_id: "hookver-pinned-7",
        workspace_id: "workspace-1",
        run_id: "run-1",
        lifecycle_point: "tool.before_execute",
        state,
        decision: state === "awaiting_approval" ? "approval_required" : state === "completed" ? "continue" : null,
        approval_id: state === "awaiting_approval" ? "approval-7" : null,
        error: state === "failed" ? "sandbox exited" : null,
        correlation_id: `correlation-${index}`,
        recursion_depth: index,
        created_at: "2026-08-11T15:00:00Z",
        updated_at: `2026-08-11T15:0${index}:00Z`,
      })) as T;
    },
  });

  const history = await catalog.hooks.recentInvocations("workspace-1");

  assert.deepEqual(history.items.map((item) => item.status), ["pending", "running", "approval-required", "succeeded", "failed"]);
  assert.equal(history.items[0]!.finishedAt, undefined);
  assert.equal(history.items[1]!.startedAt, "2026-08-11T15:01:00Z");
  assert.equal(history.items[2]!.finishedAt, undefined);
  assert.equal(history.items[2]!.approvalId, "approval-7");
  assert.equal(history.items[3]!.finishedAt, "2026-08-11T15:03:00Z");
  assert.equal(history.items[4]!.error, "sandbox exited");
  for (const item of history.items) assert.equal(item.hookVersionId, "hookver-pinned-7");
});

test("workspace repository discovery maps private remotes, protection, worktrees, and conflicts", async () => {
  const requests: BrowserHttpRequest[] = [];
  const responses: Readonly<Record<string, unknown>> = {
    "/api/v1/workspaces/workspace-1/repository": {
      id: "repository-1",
      workspace_id: "workspace-1",
      canonical_root: "/srv/workspaces/lumen-slate",
      default_branch: "main",
      head_commit: "main123",
      remote_name: "origin",
      remote_visibility: "private",
      trust_state: "trusted",
      status: "active",
    },
    "/api/v1/repositories/repository-1/worktrees": [
      {
        id: "worktree-agent-1",
        repository_id: "repository-1",
        agent_instance_id: "agent-1",
        branch: "ah/agent-1",
        base_commit: "base123",
        current_commit: "head456",
        state: "active",
        writable: true,
      },
      {
        id: "worktree-integration",
        repository_id: "repository-1",
        agent_instance_id: null,
        branch: "integration",
        base_commit: "base123",
        current_commit: "integration789",
        state: "locked",
        writable: false,
      },
    ],
    "/api/v1/repositories/repository-1/remotes": [
      { name: "origin", visibility: "private" },
    ],
    "/api/v1/repositories/repository-1/integrations": [
      { state: "conflicted", conflict_refs: { worktree_id: "worktree-integration" }, promotion_target: "main" },
    ],
    "/api/v1/repositories/repository-1/status": {
      workspace_id: "workspace-1",
      repository: true,
      clean: false,
      branch: { head: "main", oid: "main123", ahead: 2, behind: 0 },
      entries: [{ path: "src/runtime.ts", kind: "unmerged" }],
    },
  };
  const client: BrowserHttpClient = {
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      requests.push(request);
      if (!(request.path in responses)) throw new Error(`unexpected route ${request.path}`);
      return responses[request.path] as T;
    },
  };
  const catalog = createPuntyServiceClientFactory().create(client);

  const repositories = await catalog.gitWorkspaces.listRepositories("workspace-1");

  assert.deepEqual(requests.map((request) => [request.method, request.path]), [
    ["GET", "/api/v1/workspaces/workspace-1/repository"],
    ["GET", "/api/v1/repositories/repository-1/worktrees"],
    ["GET", "/api/v1/repositories/repository-1/remotes"],
    ["GET", "/api/v1/repositories/repository-1/integrations"],
    ["GET", "/api/v1/repositories/repository-1/status"],
  ]);
  assert.equal(repositories.length, 1);
  assert.deepEqual(repositories[0], {
    id: "repository-1",
    workspaceId: "workspace-1",
    displayName: "lumen-slate",
    integrationBranch: "integration",
    operatorWorktree: {
      branch: "main",
      headCommit: "main123",
      workingTree: "conflicted",
      protection: "protected",
      authority: "operator-only",
    },
    mainWorktreeProtected: true,
    remoteName: "origin",
    remoteVisibility: "private",
    trust: "trusted",
    state: "conflicted",
    worktrees: [
      {
        id: "worktree-agent-1",
        repositoryId: "repository-1",
        agentId: "agent-1",
        branch: "ah/agent-1",
        baseCommit: "base123",
        headCommit: "head456",
        state: "active",
        workingTree: "unknown",
        purpose: "agent",
        writable: true,
        privateRemote: "healthy",
      },
      {
        id: "worktree-integration",
        repositoryId: "repository-1",
        branch: "integration",
        baseCommit: "base123",
        headCommit: "integration789",
        state: "locked",
        workingTree: "conflicted",
        purpose: "integration",
        writable: false,
        privateRemote: "healthy",
      },
    ],
  });
});

test("repository discovery never invents integration identity or copies primary dirtiness to linked worktrees", async () => {
  const responses: Readonly<Record<string, unknown>> = {
    "/api/v1/workspaces/workspace-1/repository": {
      id: "repository-1",
      workspace_id: "workspace-1",
      canonical_root: "/srv/workspaces/lumen-slate",
      default_branch: "main",
      head_commit: "main123",
      remote_name: null,
      remote_visibility: "local",
      trust_state: "trusted",
      status: "active",
    },
    "/api/v1/repositories/repository-1/worktrees": [
      {
        id: "worktree-agent-1",
        repository_id: "repository-1",
        agent_instance_id: "agent-1",
        branch: "ah/agent-1",
        base_commit: "base123",
        current_commit: "agent456",
        state: "active",
        writable: true,
      },
    ],
    "/api/v1/repositories/repository-1/remotes": [],
    "/api/v1/repositories/repository-1/integrations": [
      { state: "verified", conflict_refs: {}, promotion_target: "main" },
    ],
    "/api/v1/repositories/repository-1/status": {
      workspace_id: "workspace-1",
      repository: true,
      clean: false,
      branch: { head: "main", oid: "main123", ahead: 0, behind: 0 },
      entries: [{ path: "operator-notes.md", kind: "ordinary" }],
    },
    "/api/v1/workspaces/workspace-1/git/status": {
      workspace_id: "workspace-1",
      repository: true,
      clean: false,
      branch: { head: "main", oid: "main123", ahead: 0, behind: 0 },
      entries: [{ path: "src/conflicted.ts", kind: "unmerged" }],
    },
  };
  const catalog = createPuntyServiceClientFactory().create({
    async request<T>(request: BrowserHttpRequest): Promise<T> {
      if (!(request.path in responses)) throw new Error(`unexpected route ${request.path}`);
      return responses[request.path] as T;
    },
  });

  const [repository] = await catalog.gitWorkspaces.listRepositories("workspace-1");
  const workspaceStatus = await catalog.gitWorkspaces.getWorkspaceStatus("workspace-1");

  assert.equal(repository?.integrationBranch, undefined);
  assert.equal(repository?.operatorWorktree?.workingTree, "dirty");
  assert.equal(repository?.operatorWorktree?.branch, "main");
  assert.equal(repository?.operatorWorktree?.protection, "protected");
  assert.equal(repository?.worktrees[0]?.workingTree, "unknown");
  assert.equal(repository?.worktrees[0]?.purpose, "agent");
  assert.deepEqual(workspaceStatus.conflictedPaths, ["src/conflicted.ts"]);
});

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function fakeEventSource(): EventSourceLike {
  return {
    onopen: null,
    onmessage: null,
    onerror: null,
    close: () => undefined,
  };
}
