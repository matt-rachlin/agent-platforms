import assert from "node:assert/strict";
import test from "node:test";
import type { CanonicalEvent } from "@punty/app-contracts";
import { eventToTranscriptEntry } from "../src/renderer/live-data.ts";

const REQUEST_SHA256 = "a".repeat(64);
const ARGUMENTS_SHA256 = "b".repeat(64);
const TARGET_SHA256 = "c".repeat(64);

const hookPayload = {
  approval_id: "approval_hook",
  kind: "hook_execution",
  title: "Approve git.push",
  summary: "Authorize one exact git.push command.",
  continuation_kind: "hook",
  continuation_id: "hook_invocation_1",
  command_type: "git.push",
  command_id: "command_git_push_1",
  request_sha256: REQUEST_SHA256,
  approval_scope: "once",
  approval_duration: "single_command_execution",
  workspace_id: "ws_private",
  actor_type: "operator",
  actor_id: "user_local",
} as const;

const toolIntent = {
  producer: "tool_broker",
  kind: "tool_execution",
  continuation_kind: "tool",
  continuation_id: "tool_invocation_1",
  actor_type: "agent",
  actor_id: "agent_reviewer",
  workspace_id: "ws_private",
  run_id: "run_1",
  agent_instance_id: "agent_reviewer",
  action: "tool.execute",
  resource: {
    type: "tool",
    id: "workspace.write",
    name: "Workspace writer",
    version: "1.4.0",
    operation: "tool.execute",
    side_effect: "writes_workspace",
    authority_class: "workspace_write",
    invocation_id: "tool_invocation_1",
    arguments_sha256: ARGUMENTS_SHA256,
    affected_target: {
      type: "workspace_path",
      id: "migrations/001.sql",
      label: "Generated migration",
      operation: "write",
      selector_sha256: TARGET_SHA256,
    },
    authority: {
      tools: ["workspace.write"],
      max_side_effect: "workspace_write",
      allow_network: false,
      readable_scopes: ["workspace:."],
      writable_scopes: ["workspace:migrations"],
      connection_refs: [],
      network_scope: "none",
    },
  },
  requested_scope: "once",
  duration: "single_execution",
  request_sha256: REQUEST_SHA256,
  resumable: true,
} as const;

const skillIntent = {
  producer: "skill_platform",
  kind: "skill_invocation",
  continuation_kind: "skill",
  continuation_id: "skill_invocation_4",
  actor_type: "agent",
  actor_id: "agent_root",
  workspace_id: "ws_private",
  run_id: "run_1",
  agent_instance_id: "agent_root",
  action: "skill.invoke",
  resource: {
    type: "skill_version",
    id: "skill_version_4",
    name: "/release-check",
    version: "4.0.0",
    operation: "skill.invoke",
    side_effect: "workspace_write",
    authority_class: "credentialed_network",
    invocation_id: "skill_invocation_4",
    arguments_sha256: ARGUMENTS_SHA256,
    affected_target: {
      type: "workspace",
      id: "ws_private",
      label: "Private workspace",
      operation: "write",
      selector_sha256: TARGET_SHA256,
    },
    authority: {
      tools: ["workspace.write", "network.fetch"],
      max_side_effect: "credentialed_action",
      allow_network: true,
      readable_scopes: ["workspace:."],
      writable_scopes: ["workspace:generated"],
      connection_refs: ["connection:release-registry"],
      network_scope: "allowlist.release_registry",
    },
  },
  requested_scope: "once",
  duration: "single_execution",
  request_sha256: REQUEST_SHA256,
  resumable: true,
} as const;

function runtimeIntent(producer: "demo_runtime" | "graph_runtime") {
  return {
    producer,
    kind: "runtime_review",
    continuation_kind: "runtime",
    continuation_id: `${producer}_continuation_1`,
    actor_type: "agent",
    actor_id: "agent_root",
    workspace_id: "ws_private",
    run_id: "run_1",
    action: "runtime.continue",
    resource: {
      type: "run",
      id: "run_1",
      name: producer === "demo_runtime" ? "demo review" : "graph review",
      operation: "runtime.continue",
      side_effect: "runtime_state_transition",
      authority_class: "single_runtime_continuation",
    },
    requested_scope: "once",
    duration: "single_execution",
    request_sha256: REQUEST_SHA256,
    resumable: true,
  } as const;
}

const completeApprovalCases = [
  {
    name: "command Hook compatibility contract",
    event: approvalEvent(hookPayload, "hook_service"),
    expected: {
      consentReady: true,
      missingEvidence: [],
      title: "Approve git.push",
      summary: "Authorize one exact git.push command.",
      approvalId: "approval_hook",
      producer: "hook_service",
      approvalKind: "hook_execution",
      action: "git.push",
      resource: "workspace:ws_private",
      resourceType: "workspace",
      resourceId: "ws_private",
      actorType: "operator",
      actorId: "user_local",
      requestedScope: "once",
      duration: "single_command_execution",
      requestSha256: REQUEST_SHA256,
      continuationKind: "hook",
      continuationId: "hook_invocation_1",
      commandId: "command_git_push_1",
      workspaceId: "ws_private",
      resumable: true,
    },
  },
  {
    name: "Tool intent duplicated at the canonical event boundary",
    event: approvalEvent({ id: "approval_tool", title: "Approve workspace.write", summary: "Write one bounded workspace resource.", ...toolIntent, details: toolIntent }),
    expected: {
      consentReady: true,
      missingEvidence: [],
      title: "Approve workspace.write",
      summary: "Write one bounded workspace resource.",
      approvalId: "approval_tool",
      producer: "tool_broker",
      approvalKind: "tool_execution",
      action: "tool.execute",
      resource: "tool:workspace.write",
      resourceType: "tool",
      resourceId: "workspace.write",
      resourceName: "Workspace writer",
      resourceVersion: "1.4.0",
      resourceOperation: "tool.execute",
      sideEffect: "writes_workspace",
      authorityClass: "workspace_write",
      resourceInvocationId: "tool_invocation_1",
      argumentsSha256: ARGUMENTS_SHA256,
      affectedTarget: "workspace_path:migrations/001.sql",
      affectedTargetType: "workspace_path",
      affectedTargetId: "migrations/001.sql",
      affectedTargetLabel: "Generated migration",
      affectedTargetOperation: "write",
      affectedTargetSelectorSha256: TARGET_SHA256,
      authorityTools: "workspace.write",
      authorityMaxSideEffect: "workspace_write",
      authorityAllowNetwork: false,
      authorityReadableScopes: "workspace:.",
      authorityWritableScopes: "workspace:migrations",
      authorityConnectionRefs: "(none)",
      authorityNetworkScope: "none",
      actorType: "agent",
      actorId: "agent_reviewer",
      requestedScope: "once",
      duration: "single_execution",
      requestSha256: REQUEST_SHA256,
      continuationKind: "tool",
      continuationId: "tool_invocation_1",
      workspaceId: "ws_private",
      resumable: true,
    },
  },
  {
    name: "Skill intent nested in details",
    event: approvalEvent({ id: "approval_skill", title: "Approve Skill invocation", summary: "Grant one immutable Skill version its bounded authority.", details: skillIntent }),
    expected: {
      consentReady: true,
      missingEvidence: [],
      title: "Approve Skill invocation",
      summary: "Grant one immutable Skill version its bounded authority.",
      approvalId: "approval_skill",
      producer: "skill_platform",
      approvalKind: "skill_invocation",
      action: "skill.invoke",
      resource: "skill_version:skill_version_4",
      resourceType: "skill_version",
      resourceId: "skill_version_4",
      resourceName: "/release-check",
      resourceVersion: "4.0.0",
      resourceOperation: "skill.invoke",
      sideEffect: "workspace_write",
      authorityClass: "credentialed_network",
      resourceInvocationId: "skill_invocation_4",
      argumentsSha256: ARGUMENTS_SHA256,
      affectedTarget: "workspace:ws_private",
      affectedTargetType: "workspace",
      affectedTargetId: "ws_private",
      affectedTargetLabel: "Private workspace",
      affectedTargetOperation: "write",
      affectedTargetSelectorSha256: TARGET_SHA256,
      authorityTools: "workspace.write, network.fetch",
      authorityMaxSideEffect: "credentialed_action",
      authorityAllowNetwork: true,
      authorityReadableScopes: "workspace:.",
      authorityWritableScopes: "workspace:generated",
      authorityConnectionRefs: "connection:release-registry",
      authorityNetworkScope: "allowlist.release_registry",
      actorType: "agent",
      actorId: "agent_root",
      requestedScope: "once",
      duration: "single_execution",
      requestSha256: REQUEST_SHA256,
      continuationKind: "skill",
      continuationId: "skill_invocation_4",
      workspaceId: "ws_private",
      resumable: true,
    },
  },
  ...(["demo_runtime", "graph_runtime"] as const).map((producer) => {
    const intent = runtimeIntent(producer);
    return {
      name: `${producer} bounded runtime intent`,
      event: approvalEvent({ id: `approval_${producer}`, title: "Review runtime continuation", summary: "Continue one interrupted run after operator review.", ...intent }),
      expected: {
        consentReady: true,
        missingEvidence: [],
        title: "Review runtime continuation",
        summary: "Continue one interrupted run after operator review.",
        approvalId: `approval_${producer}`,
        producer,
        approvalKind: "runtime_review",
        action: "runtime.continue",
        resource: "run:run_1",
        resourceType: "run",
        resourceId: "run_1",
        resourceName: producer === "demo_runtime" ? "demo review" : "graph review",
        resourceOperation: "runtime.continue",
        sideEffect: "runtime_state_transition",
        authorityClass: "single_runtime_continuation",
        actorType: "agent",
        actorId: "agent_root",
        requestedScope: "once",
        duration: "single_execution",
        requestSha256: REQUEST_SHA256,
        continuationKind: "runtime",
        continuationId: `${producer}_continuation_1`,
        workspaceId: "ws_private",
        resumable: true,
      },
    };
  }),
] as const;

for (const approvalCase of completeApprovalCases) {
  test(`approval transcript normalizes ${approvalCase.name}`, () => {
    const entry = eventToTranscriptEntry(approvalCase.event);
    assert.deepEqual(entry.data, approvalCase.expected);
  });
}

const requiredToolFields = [
  "producer",
  "kind",
  "continuation_kind",
  "continuation_id",
  "actor_type",
  "actor_id",
  "workspace_id",
  "action",
  "resource",
  "requested_scope",
  "duration",
  "request_sha256",
  "resumable",
] as const;

for (const missing of requiredToolFields) {
  test(`approval transcript fails closed without ${missing}`, () => {
    const intent: Record<string, unknown> = { ...toolIntent };
    delete intent[missing];
    const data = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...intent })).data as Record<string, unknown>;
    assert.equal(data.consentReady, false);
    assert.ok((data.missingEvidence as readonly string[]).length > 0);
  });
}

for (const unsupportedScope of ["run", "workspace", "single_invocation", "exact_ref"]) {
  test(`approval transcript rejects unsupported decision scope ${unsupportedScope}`, () => {
    const data = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, requested_scope: unsupportedScope })).data as Record<string, unknown>;
    assert.equal(data.consentReady, false);
    assert.ok((data.missingEvidence as readonly string[]).includes("one-shot decision scope"));
  });
}

test("Hook compatibility contract also rejects broader decision scopes", () => {
  for (const approvalScope of ["run", "workspace", "single_invocation"]) {
    const data = eventToTranscriptEntry(approvalEvent({ ...hookPayload, approval_scope: approvalScope }, "hook_service")).data as Record<string, unknown>;
    assert.equal(data.consentReady, false);
  }
});

test("producer-specific risk and authority evidence is mandatory", () => {
  for (const missing of ["side_effect", "authority_class", "affected_target", "authority"] as const) {
    const toolResource = { ...toolIntent.resource } as Record<string, unknown>;
    delete toolResource[missing];
    const toolData = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, resource: toolResource })).data as Record<string, unknown>;
    assert.equal(toolData.consentReady, false);
  }

  for (const missing of ["side_effect", "authority_class", "invocation_id", "arguments_sha256", "affected_target", "authority"] as const) {
    const skillResource = { ...skillIntent.resource } as Record<string, unknown>;
    delete skillResource[missing];
    const skillData = eventToTranscriptEntry(approvalEvent({ id: "approval_skill", title: "Approve Skill", summary: "Review one Skill invocation.", ...skillIntent, resource: skillResource })).data as Record<string, unknown>;
    assert.equal(skillData.consentReady, false);
  }
});

test("read-only Skill authority does not invent an affected target", () => {
  const resource = { ...skillIntent.resource, side_effect: "read_only" } as Record<string, unknown>;
  delete resource.affected_target;
  const data = eventToTranscriptEntry(approvalEvent({ id: "approval_skill", title: "Approve read-only Skill", summary: "Review one immutable read-only Skill invocation.", ...skillIntent, resource })).data as Record<string, unknown>;
  assert.equal(data.consentReady, true);
  assert.equal(data.affectedTarget, undefined);
});

test("malformed, conflicting, or raw content evidence cannot become approvable", () => {
  const malformed = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, request_sha256: "not-a-sha256" })).data as Record<string, unknown>;
  assert.equal(malformed.consentReady, false);

  const conflicting = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, details: { ...toolIntent, action: "network.fetch" } })).data as Record<string, unknown>;
  assert.equal(conflicting.consentReady, false);
  assert.equal(conflicting.action, undefined);

  const conflictingResource = eventToTranscriptEntry(approvalEvent({
    id: "approval_tool",
    title: "Approve Tool",
    summary: "Review one Tool execution.",
    ...toolIntent,
    details: {
      ...toolIntent,
      resource: {
        ...toolIntent.resource,
        affected_target: { ...toolIntent.resource.affected_target, id: "migrations/a-different.sql" },
      },
    },
  })).data as Record<string, unknown>;
  assert.equal(conflictingResource.consentReady, false);
  assert.equal(conflictingResource.resource, undefined);

  for (const resource of [
    { ...toolIntent.resource, affected_target: { ...toolIntent.resource.affected_target, selector_sha256: "invalid" } },
    { ...toolIntent.resource, authority: { ...toolIntent.resource.authority, tools: ["workspace.write", "workspace.write"] } },
    { ...toolIntent.resource, authority: { ...toolIntent.resource.authority, raw_policy: { token: "must-never-render" } } },
  ]) {
    const data = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, resource })).data as Record<string, unknown>;
    assert.equal(data.consentReady, false);
    assert.equal(data.resource, undefined);
    assert.doesNotMatch(JSON.stringify(data), /must-never-render|raw_policy|token/);
  }

  const resourceWithRawArguments = { ...toolIntent.resource, arguments: { token: "must-never-render" } };
  const raw = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, resource: resourceWithRawArguments })).data as Record<string, unknown>;
  assert.equal(raw.consentReady, false);
  assert.doesNotMatch(JSON.stringify(raw), /must-never-render|token|arguments/);

  const rawTopLevel = eventToTranscriptEntry(approvalEvent({ id: "approval_tool", title: "Approve Tool", summary: "Review one Tool execution.", ...toolIntent, arguments: { token: "must-never-render" } })).data as Record<string, unknown>;
  assert.equal(rawTopLevel.consentReady, false);
  assert.ok((rawTopLevel.missingEvidence as readonly string[]).includes("raw request content excluded"));
  assert.doesNotMatch(JSON.stringify(rawTopLevel), /must-never-render|token/);
});

test("tool and execution events project the canonical event, not a summary string", () => {
  const requested = eventToTranscriptEntry({
    ...approvalEvent({ tool: "workspace.write", version: "1.0.0", arguments: { path: "a.txt", content: "b" } }),
    eventId: "event_tool_requested",
    eventType: "tool.requested",
    actor: { type: "agent", id: "agentinst_child" },
  } as CanonicalEvent);
  assert.equal(requested.kind, "tool.call");
  // The Tool role, not the emitting agent: otherwise the Tool filter hides it.
  assert.equal(requested.role, "tool");
  assert.equal(requested.author, "Tool · workspace.write");
  const requestedData = requested.data as Record<string, unknown>;
  assert.equal(requestedData.eventKind, "tool.requested");
  assert.equal(requestedData.toolName, "workspace.write");
  assert.equal(requestedData.eventId, "event_tool_requested");
  assert.equal(requestedData.actor, "agent:agentinst_child");
  assert.equal(requestedData.correlation, "corr_approval");
  assert.equal(requestedData.version, "1.0.0");
  assert.deepEqual(requestedData.arguments, { path: "a.txt", content: "b" });
  // The name is rendered as the heading badge, never duplicated as a payload row.
  assert.equal("tool" in requestedData, false);

  const queued = eventToTranscriptEntry({
    ...approvalEvent({ tool_name: "workspace.write", backend: "native" }),
    eventId: "event_execution_queued",
    eventType: "execution.queued",
    actor: { type: "system", id: "execution_manager" },
  } as CanonicalEvent);
  assert.equal(queued.kind, "tool.result");
  const queuedData = queued.data as Record<string, unknown>;
  assert.equal(queuedData.eventKind, "execution.queued");
  assert.equal(queuedData.toolName, "workspace.write");
  assert.equal(queuedData.backend, "native");
  assert.equal("tool_name" in queuedData, false);
});

test("non-tool events keep their existing transcript mapping", () => {
  const agent = eventToTranscriptEntry({
    ...approvalEvent({ content: "completed" }),
    eventId: "event_agent",
    eventType: "agent.message_sent",
    actor: { type: "agent", id: "agentinst_child" },
  } as CanonicalEvent);
  assert.equal(agent.kind, "text.agent");
  assert.equal(agent.role, "delegated-agent");
  assert.equal(agent.data, "completed");

  const system = eventToTranscriptEntry({
    ...approvalEvent({}),
    eventId: "event_run",
    eventType: "run.started",
  } as CanonicalEvent);
  assert.equal(system.kind, "text.system");
  assert.equal(system.data, "run.started · canonical event event_run");
});

function approvalEvent(payload: Readonly<Record<string, unknown>>, producerActorId = "approval_service"): CanonicalEvent {
  return {
    eventId: "event_approval",
    eventType: "approval.requested",
    occurredAt: "2026-08-11T02:00:00Z",
    cursor: "1",
    correlationId: "corr_approval",
    actor: { type: "system", id: producerActorId },
    workspaceId: "ws_private",
    payload,
  } as CanonicalEvent;
}
