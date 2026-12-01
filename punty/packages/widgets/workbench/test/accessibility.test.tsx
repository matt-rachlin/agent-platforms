import { renderToStaticMarkup } from "react-dom/server";
import { expect, it } from "vitest";
import { ApprovalTranscriptBlock, WorkbenchReactHost, createWorkbenchComposition, createWorkbenchFixture } from "../src/index.ts";
import type { JsonValue } from "@punty/app-contracts";
import type { TranscriptBlock, WidgetContext } from "@punty/widget-runtime";

it("emits named landmarks, controls, tabs, switches, and a dialog contract", () => {
  const fixture = createWorkbenchFixture({ scenario: "palette" });
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true });
  composition.palette.open();
  const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="palette" />);
  expect(markup).toContain('<main class="wb-app" aria-label="Punty workbench"');
  expect(markup).toContain('aria-label="Conversation transcript"');
  expect(markup).toContain('aria-label="Configuration notebook"');
  expect(markup).toContain('role="tab"');
  expect(markup).toContain('role="switch"');
  expect(markup).toContain('role="dialog"');
  expect(markup).toContain('aria-modal="true"');
  expect(markup).toContain('aria-label="Search Skills"');
  expect(markup).not.toMatch(/<button(?:(?!aria-label|>[^<\s]).)*><\/button>/);
});

it("gives lifecycle editors modal names, explicit JSON labels, focus targets, and Escape dismissal contracts", () => {
  const fixture = createWorkbenchFixture();
  const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId });
  composition.selection.select("lifecycleEditor", "hook:simulate");
  const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="hooks" />);
  expect(markup).toContain('aria-label="Hook editor"');
  expect(markup).toContain('aria-modal="true"');
  expect(markup).toContain('tabindex="-1"');
  expect(markup).toContain('data-keyboard-dismiss="Escape"');
  expect(markup).toContain('aria-label="Hook manifest JSON"');
  expect(markup).toContain('aria-label="Typed Hook invocation context JSON"');
  expect(markup).toContain('aria-label="Close Hook editor"');
  expect(markup).toContain('aria-label="Hook lifecycle command controls"');
});

const readyApprovalCases: readonly TranscriptBlock[] = [
  {
    id: "approval-hook",
    kind: "approval",
    data: {
      title: "Approve git.push",
      summary: "Authorize one exact git.push command.",
      approvalId: "approval-hook",
      consentReady: true,
      producer: "hook_service",
      approvalKind: "hook_execution",
      action: "git.push",
      resource: "workspace:ws-private",
      resourceType: "workspace",
      resourceId: "ws-private",
      actorType: "operator",
      actorId: "user_local",
      workspaceId: "ws-private",
      requestedScope: "once",
      duration: "single_command_execution",
      requestSha256: "a".repeat(64),
      continuationKind: "hook",
      continuationId: "hook-invocation-1",
      commandId: "command-git-push-1",
      resumable: true,
    },
  },
  {
    id: "approval-tool",
    kind: "approval",
    data: {
      title: "Approve workspace.write",
      summary: "Write one bounded workspace resource.",
      approvalId: "approval-tool",
      consentReady: true,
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
      affectedTarget: "workspace_path:migrations/001.sql",
      affectedTargetType: "workspace_path",
      affectedTargetId: "migrations/001.sql",
      affectedTargetLabel: "Generated migration",
      affectedTargetOperation: "write",
      affectedTargetSelectorSha256: "d".repeat(64),
      authorityTools: "workspace.write",
      authorityMaxSideEffect: "workspace_write",
      authorityAllowNetwork: false,
      authorityReadableScopes: "workspace:.",
      authorityWritableScopes: "workspace:migrations",
      authorityConnectionRefs: "(none)",
      authorityNetworkScope: "none",
      actorType: "agent",
      actorId: "agent-reviewer",
      workspaceId: "ws-private",
      requestedScope: "once",
      duration: "single_execution",
      requestSha256: "b".repeat(64),
      continuationKind: "tool",
      continuationId: "tool-invocation-1",
      resumable: true,
    },
  },
  {
    id: "approval-skill",
    kind: "approval",
    data: {
      title: "Approve Skill invocation",
      summary: "Grant one immutable Skill version its bounded authority.",
      approvalId: "approval-skill",
      consentReady: true,
      producer: "skill_platform",
      approvalKind: "skill_invocation",
      action: "skill.invoke",
      resource: "skill_version:skill-version-4",
      resourceType: "skill_version",
      resourceId: "skill-version-4",
      resourceName: "/release-check",
      resourceVersion: "4.0.0",
      resourceOperation: "skill.invoke",
      sideEffect: "workspace_write",
      authorityClass: "credentialed_network",
      resourceInvocationId: "skill-invocation-4",
      argumentsSha256: "c".repeat(64),
      affectedTarget: "workspace:ws-private",
      affectedTargetType: "workspace",
      affectedTargetId: "ws-private",
      affectedTargetLabel: "Private workspace",
      affectedTargetOperation: "write",
      affectedTargetSelectorSha256: "d".repeat(64),
      authorityTools: "workspace.write, network.fetch",
      authorityMaxSideEffect: "credentialed_action",
      authorityAllowNetwork: true,
      authorityReadableScopes: "workspace:.",
      authorityWritableScopes: "workspace:generated",
      authorityConnectionRefs: "connection:release-registry",
      authorityNetworkScope: "allowlist.release_registry",
      actorType: "agent",
      actorId: "agent-root",
      workspaceId: "ws-private",
      requestedScope: "once",
      duration: "single_execution",
      requestSha256: "c".repeat(64),
      continuationKind: "skill",
      continuationId: "skill-invocation-4",
      resumable: true,
    },
  },
];

for (const ready of readyApprovalCases) {
  it(`shows complete consent evidence for ${ready.id}`, () => {
    const markup = renderToStaticMarkup(
      <ApprovalTranscriptBlock block={ready} context={inertContext()} />,
    );
    expect(markup).toContain('aria-label="Approval consent evidence"');
    expect(markup).toMatch(/<dt>Producer<\/dt><dd>[^<]+ · [^<]+<\/dd>/);
    expect(markup).toMatch(/<dt>Action<\/dt><dd>[^<]+<\/dd>/);
    expect(markup).toMatch(/<dt>Resource<\/dt><dd>[^<]+<\/dd>/);
    expect(markup).toMatch(/<dt>Actor<\/dt><dd>[^<]+ · [^<]+<\/dd>/);
    expect(markup).toMatch(/<dt>Workspace<\/dt><dd>[^<]+<\/dd>/);
    expect(markup).toMatch(/<dt>Decision scope<\/dt><dd>once<\/dd>/);
    expect(markup).toMatch(/<dt>Duration<\/dt><dd>[^<]+<\/dd>/);
    expect(markup).toMatch(/<dt>Request fingerprint<\/dt><dd><code[^>]*>[abc]{64}<\/code><\/dd>/);
    expect(markup).toMatch(/<dt>Continuation<\/dt><dd>[^<]+ · [^<]+<\/dd>/);
    expect(markup).toContain('aria-label="Deny approval request"');
    expect(markup).not.toMatch(/aria-label="Deny approval request"[^>]*disabled/);
    expect(markup).toMatch(/<button class="is-primary" type="button" title="Approve once · [^"]+">Approve once<\/button>/);
  });
}

it("renders Tool side effects and Skill authority without rendering raw arguments", () => {
  const toolMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={readyApprovalCases[1]!} context={inertContext()} />);
  expect(toolMarkup).toMatch(/<dt>Side effect<\/dt><dd>writes_workspace<\/dd>/);
  expect(toolMarkup).toMatch(/<dt>Authority \/ resource scope<\/dt><dd>workspace_write<\/dd>/);
  expect(toolMarkup).toMatch(/<dt>Affected target<\/dt><dd>workspace_path:migrations\/001\.sql<\/dd>/);
  expect(toolMarkup).toMatch(/<dt>Effective max side effect<\/dt><dd>workspace_write<\/dd>/);
  const skillMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={readyApprovalCases[2]!} context={inertContext()} />);
  expect(skillMarkup).toMatch(/<dt>Authority \/ resource scope<\/dt><dd>credentialed_network<\/dd>/);
  expect(skillMarkup).toMatch(/<dt>Arguments fingerprint<\/dt><dd><code[^>]*>c{64}<\/code><\/dd>/);
  expect(skillMarkup).toMatch(/<dt>Network authority<\/dt><dd>allowed · allowlist\.release_registry<\/dd>/);
  expect(`${toolMarkup}${skillMarkup}`).not.toMatch(/argumentsText|access_token|request_content/);
});

const requiredCardFields = ["approvalId", "title", "summary", "producer", "approvalKind", "action", "resource", "resourceType", "resourceId", "actorType", "actorId", "workspaceId", "requestedScope", "duration", "requestSha256", "continuationKind", "continuationId", "resumable"] as const;

for (const missing of requiredCardFields) {
  it(`fails closed without card evidence ${missing} while keeping Deny enabled`, () => {
    const source = readyApprovalCases[2]!;
    const data = { ...(source.data as Record<string, JsonValue>) };
    delete data[missing];
    const markup = renderToStaticMarkup(
      <ApprovalTranscriptBlock block={{ ...source, id: `missing-${missing}`, data }} context={inertContext()} />,
    );
    expect(markup).toContain('role="alert"');
    expect(markup).toContain("Deny remains available.");
    expect(markup).toMatch(/aria-label="Deny approval request"[^>]*>Deny<\/button>/);
    expect(markup).not.toMatch(/aria-label="Deny approval request"[^>]*disabled/);
    expect(markup).toMatch(/<button class="is-primary" type="button" disabled=""/);
  });
}

for (const unsupportedScope of ["run", "workspace", "single_invocation"] as const) {
  it(`independently rejects unsupported card decision scope ${unsupportedScope}`, () => {
    const source = readyApprovalCases[2]!;
    const data = { ...(source.data as Record<string, JsonValue>), requestedScope: unsupportedScope, consentReady: true };
    const markup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...source, id: `scope-${unsupportedScope}`, data }} context={inertContext()} />);
    expect(markup).toMatch(/<dt>Decision scope<\/dt><dd>[^<]+<\/dd>/);
    expect(markup).toMatch(/<button class="is-primary" type="button" disabled=""/);
    expect(markup).not.toMatch(/aria-label="Deny approval request"[^>]*disabled/);
  });
}

it("independently requires producer-specific risk evidence", () => {
  const tool = readyApprovalCases[1]!;
  const toolData = { ...(tool.data as Record<string, JsonValue>) };
  delete toolData.sideEffect;
  const toolMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...tool, data: toolData }} context={inertContext()} />);
  expect(toolMarkup).toContain("Tool side-effect risk");
  expect(toolMarkup).toMatch(/<button class="is-primary" type="button" disabled=""/);

  const skill = readyApprovalCases[2]!;
  const skillData = { ...(skill.data as Record<string, JsonValue>) };
  delete skillData.authorityClass;
  const skillMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...skill, data: skillData }} context={inertContext()} />);
  expect(skillMarkup).toContain("Skill authority class");
  expect(skillMarkup).toMatch(/<button class="is-primary" type="button" disabled=""/);

  const targetData = { ...(tool.data as Record<string, JsonValue>) };
  delete targetData.affectedTargetSelectorSha256;
  const targetMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...tool, data: targetData }} context={inertContext()} />);
  expect(targetMarkup).toContain("target selector fingerprint");
  expect(targetMarkup).toMatch(/<button class="is-primary" type="button" disabled=""/);

  const authorityData = { ...(skill.data as Record<string, JsonValue>) };
  delete authorityData.authorityNetworkScope;
  const authorityMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...skill, data: authorityData }} context={inertContext()} />);
  expect(authorityMarkup).toContain("effective authority");
  expect(authorityMarkup).toMatch(/<button class="is-primary" type="button" disabled=""/);

  const mismatchedTargetData = { ...(tool.data as Record<string, JsonValue>), affectedTarget: "workspace_path:migrations/a-different.sql", consentReady: true };
  const mismatchedTargetMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...tool, data: mismatchedTargetData }} context={inertContext()} />);
  expect(mismatchedTargetMarkup).toContain("affected target");
  expect(mismatchedTargetMarkup).toMatch(/<button class="is-primary" type="button" disabled=""/);

  const malformedAuthorityData = { ...(skill.data as Record<string, JsonValue>), authorityMaxSideEffect: "unbounded", consentReady: true };
  const malformedAuthorityMarkup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...skill, data: malformedAuthorityData }} context={inertContext()} />);
  expect(malformedAuthorityMarkup).toContain("effective authority");
  expect(malformedAuthorityMarkup).toMatch(/<button class="is-primary" type="button" disabled=""/);
});

it("does not trust a consentReady flag without independently valid evidence", () => {
  const incomplete: TranscriptBlock = {
    id: "approval-untrusted-flag",
    kind: "approval",
    data: { approvalId: "approval-untrusted-flag", consentReady: true, title: "Approval required" },
  };
  const markup = renderToStaticMarkup(
    <ApprovalTranscriptBlock block={incomplete} context={inertContext()} />,
  );
  expect(markup).toContain('role="alert"');
  expect(markup).toMatch(/<button class="is-primary" type="button" disabled=""/);
  expect(markup).not.toMatch(/aria-label="Deny approval request"[^>]*disabled/);
});

it("never renders raw request content and refuses approval when it is present", () => {
  const source = readyApprovalCases[2]!;
  const data = { ...(source.data as Record<string, JsonValue>), argumentsText: "--token must-never-render", consentReady: true };
  const markup = renderToStaticMarkup(<ApprovalTranscriptBlock block={{ ...source, id: "approval-raw-content", data }} context={inertContext()} />);
  expect(markup).not.toContain("must-never-render");
  expect(markup).toContain("raw request content excluded");
  expect(markup).toMatch(/<button class="is-primary" type="button" disabled=""/);
  expect(markup).not.toMatch(/aria-label="Deny approval request"[^>]*disabled/);
});

function inertContext(): WidgetContext {
  return {
    widgetId: "test.approval",
    instanceId: "test.approval.instance",
    projections: { subscribe: () => () => undefined, snapshot: () => undefined },
    services: { has: () => false, get: () => { throw new Error("unavailable"); } },
    capabilities: { has: () => false, require: () => { throw new Error("unavailable"); } },
    dispatch: async () => ({ status: "accepted" }),
  } as unknown as WidgetContext;
}
