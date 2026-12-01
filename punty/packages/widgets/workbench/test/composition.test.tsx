import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { ReactNode } from "react";
import {
  HOOK_LIFECYCLE_COMMAND_IDS,
  SHELL_COMMAND_IDS,
  SKILL_LIFECYCLE_COMMAND_IDS,
  WORKSPACE_COMMAND_IDS,
  type HookManifestDocument,
  type JsonValue,
  type SkillCatalogDetail,
  type SkillManifestDocument,
} from "@punty/app-contracts";
import { WidgetScopeError, type LayoutEnvironment, type ResolvedLayoutNode, type TranscriptBlock, type WidgetContext } from "@punty/widget-runtime";
import {
  WorkbenchPalette,
  WorkbenchReactHost,
  createAlternateConfigurationPage,
  createAlternateHookEditorRegistration,
  createAlternateSkillEditorRegistration,
  createAlternateTaskRegistration,
  createAlternateTranscriptRenderer,
  createWorkbenchComposition,
  createWorkbenchFixture,
  createUnavailableProjectionStore,
} from "../src/index.ts";

const environment: LayoutEnvironment = Object.freeze({
  featureFlags: Object.freeze({ "feature.skill-palette": true, "feature.configuration": true }),
  projectionHealth: Object.freeze({}),
  capabilities: new Set(["overlay.skill-palette"]),
  viewport: Object.freeze({ width: 2048, height: 1152 }),
});

describe("registry-driven Lumen Slate workbench", () => {
  it("resolves every hierarchical node type and renders the required workbench vocabulary", () => {
    const fixture = createWorkbenchFixture();
    const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, viewport: environment.viewport });
    const types = collectNodeTypes(composition.layout.root);
    expect(types).toEqual(new Set(["split", "stack", "tabs", "widget", "overlay-slot", "conditional"]));
    expect(composition.layout.diagnostics).toEqual([]);

    const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="default" />);
    for (const label of ["Tasks", "Delegated Agents", "Managed Running Shells", "Primary Agent", "Workspace", "Conversations", "Tools", "KB", "Skills", "Agents", "Hooks", "Cron", "Settings"]) {
      expect(markup).toContain(label);
    }
    expect(markup).toContain("Linked Agent Worktrees");
    expect(markup).toContain("main · operator");
    expect(markup).toContain("ah/integration/electron-evolution");
    expect(markup).not.toContain("Widget unavailable");
  });

  it("applies feature flag overrides at layout resolution without rewriting the shell manifest", () => {
    const fixture = createWorkbenchFixture();
    const enabled = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      fixture: true,
      viewport: environment.viewport,
    });
    const disabled = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      fixture: true,
      viewport: environment.viewport,
      featureFlags: {
        "feature.skill-palette": false,
        "feature.configuration": false,
      },
    });
    const paletteOnlyDisabled = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      fixture: true,
      viewport: environment.viewport,
      featureFlags: { "feature.skill-palette": false },
    });
    const configurationOnlyDisabled = createWorkbenchComposition({
      projections: fixture.store,
      services: fixture.services,
      fixture: true,
      viewport: environment.viewport,
      featureFlags: { "feature.configuration": false },
    });
    disabled.palette.open("review");

    expect(disabled.layout.manifest).toEqual(enabled.layout.manifest);
    expect(disabled.registries.widgets.require("workbench.skill-palette").id).toBe("workbench.skill-palette");
    expect(disabled.registries.configurationPages.ordered()).toHaveLength(7);
    const skillPaletteCondition = findConditional(disabled.layout.root, "skill-palette-condition");
    const configurationCondition = findConditional(disabled.layout.root, "configuration-condition");
    expect(skillPaletteCondition?.matched).toBe(false);
    expect(skillPaletteCondition?.active).toBeUndefined();
    expect(configurationCondition?.matched).toBe(false);
    expect(configurationCondition?.active).toBeUndefined();
    expect(findConditional(paletteOnlyDisabled.layout.root, "skill-palette-condition")?.matched).toBe(false);
    expect(findConditional(paletteOnlyDisabled.layout.root, "configuration-condition")?.matched).toBe(true);
    expect(findConditional(configurationOnlyDisabled.layout.root, "skill-palette-condition")?.matched).toBe(true);
    expect(findConditional(configurationOnlyDisabled.layout.root, "configuration-condition")?.matched).toBe(false);
    expect(findWidget(disabled.layout.root, "workbench.skill-palette")).toBeUndefined();
    expect(findWidget(disabled.layout.root, "configuration.tools")).toBeUndefined();
    expect(findWidget(disabled.layout.root, "workbench.brand")).toBeDefined();
    expect(findWidget(disabled.layout.root, "workbench.transcript")).toBeDefined();
    expect(findWidget(disabled.layout.root, "workbench.workspace")).toBeDefined();

    const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={disabled.runtime} layout={disabled.layout} projections={fixture.store} scenario="default" />);
    expect(markup).not.toContain('aria-label="Skill command palette"');
    expect(markup).not.toContain('aria-label="Configuration notebook"');
    expect(markup).toContain("Punty workbench");
  });

  it("replaces task, transcript, configuration page, and layout through registries alone", () => {
    const fixture = createWorkbenchFixture();
    const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, viewport: environment.viewport });

    composition.registries.widgets.replace(createAlternateTaskRegistration());
    const taskLayout = composition.runtime.resolvePreset("layout.lumen-slate-workbench", environment);
    const taskNode = findWidget(taskLayout.root, "workbench.tasks");
    expect(taskNode).toBeDefined();
    const taskMount = composition.runtime.mountWidget(taskNode!);
    expect("output" in taskMount ? renderToStaticMarkup(<>{taskMount.output}</>) : "missing").toContain("Task queue");

    composition.registries.transcriptRenderers.replace(createAlternateTranscriptRenderer());
    const block: TranscriptBlock = { id: "message", kind: "text.agent", data: "Alternate transcript renderer" };
    const rendered = composition.runtime.renderTranscript(block, "context" in taskMount ? taskMount.context : neverContext());
    expect(renderToStaticMarkup(<>{rendered}</>)).toContain("wb-compact-transcript");

    const alternatePage = createAlternateConfigurationPage();
    composition.registries.widgets.replace(alternatePage);
    const priorPage = composition.registries.configurationPages.require("skills");
    composition.registries.configurationPages.replace({ ...priorPage, version: "2.0.0", widget: alternatePage });
    const pageMount = composition.runtime.mountConfigurationPage("skills");
    expect(renderToStaticMarkup(<>{pageMount.output}</>)).toContain("Alternate Skills page");

    const priorLayout = composition.registries.layoutPresets.require("layout.lumen-slate-workbench");
    composition.registries.layoutPresets.replace({
      ...priorLayout,
      version: "2.0.0",
      manifest: { schemaVersion: 2, layoutId: priorLayout.id, presetVersion: "2.0.0", root: { type: "widget", id: "replacement-root", widgetId: "workbench.transcript", instanceId: "replacement.transcript" } },
    });
    expect(composition.runtime.resolvePreset(priorLayout.id, environment).root.type).toBe("widget");

    composition.registries.widgets.replace(createAlternateSkillEditorRegistration());
    composition.registries.widgets.replace(createAlternateHookEditorRegistration());
    expect(composition.registries.widgets.require("workbench.skill-editor").version).toBe("2.0.0");
    expect(composition.registries.widgets.require("workbench.hook-editor").version).toBe("2.0.0");
  });

  it("mounts full-size typed Skill and Hook lifecycle editors through overlay registries", () => {
    const fixture = createWorkbenchFixture();
    const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId, viewport: environment.viewport });

    composition.selection.select("lifecycleEditor", "skill:new");
    const skillMarkup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="skills" />);
    expect(skillMarkup).toContain('role="dialog"');
    expect(skillMarkup).toContain('aria-label="Skill editor"');
    expect(skillMarkup).toContain('data-keyboard-dismiss="Escape"');
    expect(skillMarkup).toContain("Skill manifest JSON");
    expect(skillMarkup).toContain("Import package");
    expect(skillMarkup).toContain("Create Skill");
    expect(skillMarkup).toContain("Command collisions remain resolver-owned");

    composition.selection.select("lifecycleEditor", "hook:simulate");
    const hookMarkup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={fixture.store} scenario="hooks" />);
    expect(hookMarkup).toContain('aria-label="Hook editor"');
    expect(hookMarkup).toContain("Typed Hook invocation context JSON");
    expect(hookMarkup).toContain("Simulate visible manifest");
    expect(hookMarkup).toContain("Reorder unavailable");
    expect(hookMarkup).toContain("no default Hook is executed");

    const hooksPage = composition.runtime.mountConfigurationPage("hooks");
    const hooksMarkup = renderToStaticMarkup(<>{hooksPage.output}</>);
    expect(hooksMarkup).toContain("system-authority adapter unavailable for non-workspace Hook lifecycle mutations");
    expect(hooksMarkup).toMatch(/Workspace trust gate[\s\S]*?<button[^>]*disabled=""[^>]*title="system-authority adapter unavailable for non-workspace Hook lifecycle mutations"/);
    expect(hooksMarkup).toMatch(/Tool authorization audit[\s\S]*?<button[^>]*>Disable<\/button>/);
  });

  it("searches and controls the keyboard palette without private transport authority", () => {
    const palette = new WorkbenchPalette();
    palette.setItems([
      { id: "review", title: "/review · Review workspace", keywords: ["workspace", "audit"] },
      { id: "test", title: "/test · Run focused tests", keywords: ["verify"] },
    ]);
    expect(palette.search("workspace audit").map((item) => item.id)).toEqual(["review"]);
    palette.open("rev");
    expect(palette.current()).toEqual({ open: true, input: "rev" });
    palette.close();
    expect(palette.current().open).toBe(false);
  });

  it("resolves collisions by exact Skill identity and exposes typed Hook actions", async () => {
    const fixture = createWorkbenchFixture();
    const ambiguous = await fixture.services.skills.resolve(fixture.workspaceId, "/review inspect this change");
    expect(ambiguous.kind).toBe("ambiguous");
    const resolved = await fixture.services.skills.resolve(fixture.workspaceId, "/skill:system/review inspect this change");
    expect(resolved.kind).toBe("resolved");
    expect(resolved.skill?.id).toBe("skill-system-review");
    const invocation = await fixture.services.skills.invoke(fixture.workspaceId, resolved.skill!.id, { argumentsText: "inspect this change" });
    expect(invocation.status).toBe("accepted");

    const hook = (await fixture.services.hooks.list(fixture.workspaceId)).find((candidate) => candidate.scope === "workspace")!;
    expect(await fixture.services.hooks.test(hook.id, { workspaceId: fixture.workspaceId, payload: { source: "test" }, correlationId: "correlation-test" }, { idempotencyKey: "desktop-hook-test-action" })).toMatchObject({ decision: "continue" });
    const disabled = await fixture.services.hooks.setEnabled(hook.id, false, hook.revision, { idempotencyKey: "desktop-hook-disable-action" });
    expect(disabled).toMatchObject({ enabled: false, status: "disabled", revision: hook.revision + 1 });
  });

  it("grants each interactive widget only its declared commands", async () => {
    const fixture = createWorkbenchFixture();
    const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId, viewport: environment.viewport });
    const composer = mountedContext(composition, "workbench.composer");
    const transcript = mountedContext(composition, "workbench.transcript");
    const shells = mountedContext(composition, "workbench.running-shells");
    const skillConfiguration = composition.runtime.mountConfigurationPage("skills").context;
    const hookConfiguration = composition.runtime.mountConfigurationPage("hooks").context;

    expect(composition.registries.widgets.require("workbench.composer").descriptor.commands).toEqual(["skill.invoke", "message.send", WORKSPACE_COMMAND_IDS.confirmGitActivation, WORKSPACE_COMMAND_IDS.reload]);
    expect(composition.registries.widgets.require("workbench.workspace").descriptor.commands).toEqual([WORKSPACE_COMMAND_IDS.select, WORKSPACE_COMMAND_IDS.reload, WORKSPACE_COMMAND_IDS.confirmGitActivation]);
    expect(composition.registries.widgets.require("workbench.transcript").descriptor.commands).toEqual(["approval.decide"]);
    expect(composition.registries.widgets.require("workbench.skill-editor").descriptor.commands).toEqual(Object.values(SKILL_LIFECYCLE_COMMAND_IDS));
    expect(composition.registries.widgets.require("workbench.hook-editor").descriptor.commands).toEqual(Object.values(HOOK_LIFECYCLE_COMMAND_IDS));
    expect(composition.registries.widgets.require("workbench.running-shells").descriptor.commands).toEqual([SHELL_COMMAND_IDS.close]);
    expect(composition.registries.widgets.require("workbench.running-shells").descriptor.capabilities).toEqual(["selection"]);
    expect(composition.registries.widgets.require("workbench.transcript").descriptor.capabilities).toEqual(["selection"]);
    expect(composition.registries.widgets.require("workbench.composer").descriptor.capabilities).toEqual(["selection", "notifications.show"]);
    expect(composition.registries.widgets.require("workbench.skill-editor").descriptor.capabilities).toEqual(["selection", "notifications.show"]);
    expect(composition.registries.widgets.require("workbench.hook-editor").descriptor.capabilities).toEqual(["selection", "notifications.show"]);
    expect(skillConfiguration.widgetId).toBe("configuration.skills");
    expect(composition.registries.widgets.require("configuration.skills").descriptor.commands).toEqual([SKILL_LIFECYCLE_COMMAND_IDS.setStatus]);
    expect(composition.registries.widgets.require("configuration.hooks").descriptor.commands).toEqual([HOOK_LIFECYCLE_COMMAND_IDS.setEnabled]);
    expect(composition.registries.widgets.require("configuration.skills").descriptor.capabilities).toEqual(["selection"]);
    expect(composition.registries.widgets.require("configuration.hooks").descriptor.capabilities).toEqual(["selection"]);

    await expect(composer.dispatch({ type: "message.send", payload: { runId: fixture.runId, content: "Send through scoped context" } })).resolves.toMatchObject({ status: "accepted" });
    await expect(composer.dispatch({ type: "skill.invoke", payload: { workspaceId: fixture.workspaceId, skillId: "skill-test", input: { argumentsText: "focused" } } })).resolves.toMatchObject({ status: "accepted" });
    await expect(transcript.dispatch({ type: "approval.decide", payload: { approvalId: "approval-42", decision: "approve" } })).resolves.toMatchObject({ status: "accepted" });
    await expect(shells.dispatch({ type: SHELL_COMMAND_IDS.close, payload: { processId: "shell-1", workspaceId: fixture.workspaceId } })).resolves.toMatchObject({ status: "accepted" });
    // The route is workspace scoped, so a session id alone cannot name it.
    await expect(shells.dispatch({ type: SHELL_COMMAND_IDS.close, payload: { processId: "shell-1" } })).resolves.toMatchObject({ status: "failed", code: "shell.close.invalid" });
    await expect(skillConfiguration.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.setStatus, payload: { skillId: "skill-test", status: "disabled", input: { workspaceId: fixture.workspaceId, expectedRevision: 3 }, idempotencyKey: "desktop-config-skill-disable" } })).resolves.toMatchObject({ status: "completed" });
    await expect(hookConfiguration.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, payload: { hookId: "hook-tool", enabled: false, expectedRevision: 3, idempotencyKey: "desktop-config-hook-disable" } })).resolves.toMatchObject({ status: "completed" });

    await expect(composer.dispatch({ type: "approval.decide", payload: { approvalId: "approval-42", decision: "approve" } })).rejects.toBeInstanceOf(WidgetScopeError);
    await expect(transcript.dispatch({ type: "message.send", payload: { runId: fixture.runId, content: "not authorized" } })).rejects.toBeInstanceOf(WidgetScopeError);
    await expect(skillConfiguration.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, payload: { hookId: "hook-trust", enabled: true, expectedRevision: 2, idempotencyKey: "desktop-config-cross-domain" } })).rejects.toBeInstanceOf(WidgetScopeError);
    await expect(hookConfiguration.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.setStatus, payload: { skillId: "skill-test", status: "enabled", input: { workspaceId: fixture.workspaceId }, idempotencyKey: "desktop-config-cross-domain" } })).rejects.toBeInstanceOf(WidgetScopeError);
    await expect(shells.dispatch({ type: "message.send", payload: { runId: fixture.runId, content: "not authorized" } })).rejects.toBeInstanceOf(WidgetScopeError);
    expect(() => skillConfiguration.services.get("skills")).toThrow(WidgetScopeError);
    expect(() => hookConfiguration.services.get("hooks")).toThrow(WidgetScopeError);
    expect(() => shells.services.get("processes")).toThrow(WidgetScopeError);
  });

  it("dispatches every typed lifecycle mutation through editor WidgetContext boundaries", async () => {
    const fixture = createWorkbenchFixture();
    const composition = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, fixture: true, workspaceId: fixture.workspaceId, runId: fixture.runId, viewport: environment.viewport });
    const skillContext = mountedContext(composition, "workbench.skill-editor");
    const hookContext = mountedContext(composition, "workbench.hook-editor");
    const skillManifest: SkillManifestDocument = { schema_version: 1, skill_id: "skill_context_new", name: "context-new", title: "Context Skill", description: "Lifecycle command scope test", version: "1.0.0", command: "context-new", scope: "workspace", owner: "user_local", status: "draft", execution: { mode: "inline" }, instructions: { entrypoint: "instructions.md" }, capability_policy: { required: ["workspace.read"] }, arguments_schema: { type: "object" }, result_schema: { type: "object" }, provenance: { source: "fixture", trust: "reviewed" } };
    const skillPackage = { manifest: skillManifest, files: { "instructions.md": "Return scoped evidence." } } as const;
    const createdSkill = await dispatchResult<SkillCatalogDetail>(skillContext, SKILL_LIFECYCLE_COMMAND_IDS.create, { input: { workspaceId: fixture.workspaceId, runId: fixture.runId, package: skillPackage } as unknown as JsonValue, idempotencyKey: "desktop-context-skill-create" });
    const versionedSkill = await dispatchResult<SkillCatalogDetail>(skillContext, SKILL_LIFECYCLE_COMMAND_IDS.createVersion, { skillId: createdSkill.definition.id, input: { workspaceId: fixture.workspaceId, package: { ...skillPackage, manifest: { ...skillManifest, version: "1.1.0" } }, expectedRevision: createdSkill.definition.revision } as unknown as JsonValue, idempotencyKey: "desktop-context-skill-version" });
    expect(versionedSkill.version.semanticVersion).toBe("1.1.0");
    await expect(skillContext.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.setStatus, payload: { skillId: createdSkill.definition.id, status: "enabled", input: { workspaceId: fixture.workspaceId, expectedRevision: versionedSkill.definition.revision }, idempotencyKey: "desktop-context-skill-enable" } })).resolves.toMatchObject({ status: "completed" });
    await expect(skillContext.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.test, payload: { skillId: createdSkill.definition.id, input: { workspaceId: fixture.workspaceId }, idempotencyKey: "desktop-context-skill-test" } })).resolves.toMatchObject({ status: "completed" });

    const deleteManifest = { ...skillManifest, skill_id: "skill_context_delete", name: "context-delete", title: "Context delete", command: "context-delete" } as const;
    const createdDeleteSkill = await dispatchResult<SkillCatalogDetail>(skillContext, SKILL_LIFECYCLE_COMMAND_IDS.create, { input: { workspaceId: fixture.workspaceId, package: { manifest: deleteManifest, files: skillPackage.files } } as unknown as JsonValue, idempotencyKey: "desktop-context-skill-create-delete" });
    await expect(skillContext.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.delete, payload: { skillId: deleteManifest.skill_id, input: { workspaceId: fixture.workspaceId, expectedRevision: createdDeleteSkill.definition.revision }, idempotencyKey: "desktop-context-skill-delete" } })).resolves.toMatchObject({ status: "completed" });

    await expect(skillContext.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.createVersion, payload: { skillId: createdSkill.definition.id, input: { workspaceId: fixture.workspaceId, package: skillPackage as unknown as JsonValue }, idempotencyKey: "desktop-context-skill-version-no-cas" } })).resolves.toMatchObject({ status: "failed", code: "lifecycle.command.invalid", retryable: false });
    await expect(skillContext.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.setStatus, payload: { skillId: createdSkill.definition.id, status: "disabled", input: { workspaceId: fixture.workspaceId }, idempotencyKey: "desktop-context-skill-status-no-cas" } })).resolves.toMatchObject({ status: "failed", code: "lifecycle.command.invalid", retryable: false });
    await expect(skillContext.dispatch({ type: SKILL_LIFECYCLE_COMMAND_IDS.delete, payload: { skillId: createdSkill.definition.id, input: { workspaceId: fixture.workspaceId }, idempotencyKey: "desktop-context-skill-delete-no-cas" } })).resolves.toMatchObject({ status: "failed", code: "lifecycle.command.invalid", retryable: false });

    const hookManifest: HookManifestDocument = { hook_id: "hook_context_new", name: "context-new", title: "Context Hook", version: "1.0.0", lifecycle_point: "tool.before_execute", kind: "validator", scope: "workspace", status: "draft", execution: { mode: "sandboxed", handler_ref: "hooks/context.py" }, failure_policy: "fail_closed", input_schema: { type: "object" }, output_schema: { type: "object" }, provenance: { source: "fixture" } };
    const createdHook = await dispatchResult<{ readonly id: string; readonly revision: number }>(hookContext, HOOK_LIFECYCLE_COMMAND_IDS.create, { workspaceId: fixture.workspaceId, manifest: hookManifest as unknown as JsonValue, idempotencyKey: "desktop-context-hook-create" });
    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.createVersion, payload: { hookId: createdHook.id, manifest: { ...hookManifest, version: "1.1.0" } as unknown as JsonValue, idempotencyKey: "desktop-context-hook-version-no-cas" } })).resolves.toMatchObject({ status: "failed", code: "lifecycle.command.invalid", retryable: false });
    const versionedHook = await dispatchResult<{ readonly revision: number }>(hookContext, HOOK_LIFECYCLE_COMMAND_IDS.createVersion, { hookId: createdHook.id, manifest: { ...hookManifest, version: "1.1.0" } as unknown as JsonValue, expectedRevision: createdHook.revision, idempotencyKey: "desktop-context-hook-version" });
    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, payload: { hookId: createdHook.id, enabled: true, expectedRevision: versionedHook.revision, idempotencyKey: "desktop-context-hook-enable" } })).resolves.toMatchObject({ status: "completed" });
    const invocation = { workspaceId: fixture.workspaceId, runId: fixture.runId, payload: { path: "src/runtime.ts" }, correlationId: "context-hook-invocation" };
    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.test, payload: { hookId: createdHook.id, context: invocation, idempotencyKey: "desktop-context-hook-test" } })).resolves.toMatchObject({ status: "completed" });
    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.simulate, payload: { manifest: hookManifest as unknown as JsonValue, context: invocation, idempotencyKey: "desktop-context-hook-simulate" } })).resolves.toMatchObject({ status: "completed" });
    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.deprecate, payload: { hookId: createdHook.id, expectedRevision: versionedHook.revision + 1, idempotencyKey: "desktop-context-hook-deprecate" } })).resolves.toMatchObject({ status: "completed" });

    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.setEnabled, payload: { hookId: createdHook.id, enabled: true, expectedRevision: 0, idempotencyKey: "desktop-context-hook-invalid-revision" } })).resolves.toMatchObject({ status: "failed", code: "lifecycle.command.invalid", retryable: false });
    await expect(hookContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.test, payload: { hookId: createdHook.id, context: invocation, idempotencyKey: "short" } })).resolves.toMatchObject({ status: "failed", code: "lifecycle.command.invalid", retryable: false });

    await expect(skillContext.dispatch({ type: HOOK_LIFECYCLE_COMMAND_IDS.simulate, payload: { manifest: hookManifest as unknown as JsonValue, context: invocation, idempotencyKey: "desktop-context-cross-scope" } })).rejects.toBeInstanceOf(WidgetScopeError);
  });

  it("executes lifecycle actions exclusively through typed Skill and Hook service ports", async () => {
    const fixture = createWorkbenchFixture();
    const skillManifest: SkillManifestDocument = { schema_version: 1, skill_id: "skill_fixture_new", name: "fixture-new", title: "Fixture new Skill", description: "Typed package lifecycle test", version: "1.0.0", command: "fixture-new", scope: "workspace", owner: "user_local", status: "draft", execution: { mode: "inline" }, instructions: { entrypoint: "instructions.md" }, capability_policy: { required: ["workspace.read"] }, arguments_schema: { type: "object" }, result_schema: { type: "object" }, provenance: { source: "fixture", trust: "operator-reviewed" } };
    const skillPackage = { manifest: skillManifest, files: { "instructions.md": "Return typed evidence." } } as const;
    const createdSkill = await fixture.services.skills.create({ workspaceId: fixture.workspaceId, package: skillPackage }, { idempotencyKey: "desktop-skill-create-fixture" });
    expect(createdSkill.definition.status).toBe("draft");
    const versionedSkill = await fixture.services.skills.createVersion(createdSkill.definition.id, { workspaceId: fixture.workspaceId, package: { ...skillPackage, manifest: { ...skillManifest, version: "1.1.0" } }, expectedRevision: createdSkill.definition.revision }, { idempotencyKey: "desktop-skill-version-fixture" });
    expect(versionedSkill.version.semanticVersion).toBe("1.1.0");
    const enabledSkill = await fixture.services.skills.setStatus(createdSkill.definition.id, "enabled", { workspaceId: fixture.workspaceId, expectedRevision: versionedSkill.definition.revision }, { idempotencyKey: "desktop-skill-enable-fixture" });
    expect(enabledSkill.status).toBe("enabled");
    const disabledSkill = await fixture.services.skills.setStatus(createdSkill.definition.id, "disabled", { workspaceId: fixture.workspaceId, expectedRevision: enabledSkill.revision }, { idempotencyKey: "desktop-skill-disable-fixture" });
    expect(disabledSkill.status).toBe("disabled");
    expect((await fixture.services.skills.test(createdSkill.definition.id, { workspaceId: fixture.workspaceId }, { idempotencyKey: "desktop-skill-test-fixture" })).status).toBe("passed");
    expect((await fixture.services.skills.setStatus(createdSkill.definition.id, "deprecated", { workspaceId: fixture.workspaceId, expectedRevision: disabledSkill.revision }, { idempotencyKey: "desktop-skill-deprecate-fixture" })).status).toBe("deprecated");
    const deleteManifest = { ...skillManifest, skill_id: "skill_fixture_delete", name: "fixture-delete", title: "Fixture delete Skill", command: "fixture-delete" } as const;
    const createdDeleteSkill = await fixture.services.skills.create({ workspaceId: fixture.workspaceId, package: { manifest: deleteManifest, files: skillPackage.files } }, { idempotencyKey: "desktop-skill-create-delete-fixture" });
    expect((await fixture.services.skills.delete(deleteManifest.skill_id, { workspaceId: fixture.workspaceId, expectedRevision: createdDeleteSkill.definition.revision }, { idempotencyKey: "desktop-skill-delete-fixture" })).deleted).toBe(true);

    const hookManifest: HookManifestDocument = { hook_id: "hook_fixture_new", name: "fixture-new", title: "Fixture Hook", version: "1.0.0", lifecycle_point: "tool.before_execute", kind: "validator", scope: "workspace", status: "draft", execution: { mode: "sandboxed", handler_ref: "hooks/fixture.py" }, failure_policy: "fail_closed", input_schema: { type: "object" }, output_schema: { type: "object" }, provenance: { source: "fixture" } };
    const createdHook = await fixture.services.hooks.create(fixture.workspaceId, hookManifest, { idempotencyKey: "desktop-hook-create-fixture" });
    expect(createdHook.manifest.lifecycle_point).toBe("tool.before_execute");
    const versionedHook = await fixture.services.hooks.createVersion(createdHook.id, { ...hookManifest, version: "1.1.0" }, createdHook.revision, { idempotencyKey: "desktop-hook-version-fixture" });
    expect(versionedHook.manifest.version).toBe("1.1.0");
    expect((await fixture.services.hooks.setEnabled(createdHook.id, true, versionedHook.revision, { idempotencyKey: "desktop-hook-enable-fixture" })).status).toBe("enabled");
    expect((await fixture.services.hooks.setEnabled(createdHook.id, false, versionedHook.revision + 1, { idempotencyKey: "desktop-hook-disable-fixture" })).status).toBe("disabled");
    const typedContext = { workspaceId: fixture.workspaceId, runId: fixture.runId, payload: { path: "src/runtime.ts" }, actorType: "operator" as const, actorId: "user_local", correlationId: "correlation-hook-fixture", effectiveCapabilities: ["workspace.read"] };
    expect((await fixture.services.hooks.test(createdHook.id, typedContext, { idempotencyKey: "desktop-hook-test-fixture" })).decision).toBe("continue");
    expect((await fixture.services.hooks.simulate(hookManifest, typedContext, { idempotencyKey: "desktop-hook-simulate-fixture" })).decision).toBe("continue");
    expect((await fixture.services.hooks.deprecate(createdHook.id, versionedHook.revision, { idempotencyKey: "desktop-hook-deprecate-fixture" })).status).toBe("deprecated");
  });

  it("renders unavailable live capabilities without fixture identities, shell output, or schedules", () => {
    const fixture = createWorkbenchFixture();
    const store = createUnavailableProjectionStore("Backend is offline");
    const composition = createWorkbenchComposition({ projections: store, services: fixture.services, viewport: environment.viewport });
    const markup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={store} scenario="live" />);
    expect(markup).toContain("workspace <b>unselected</b>");
    // The terminal states which host boundary is missing, not a backend gap:
    // this composition passes no `openShellSession` host action.
    expect(markup).toContain("This host does not attach interactive sandbox sessions");
    expect(markup).toContain("Managed shells · unavailable");
    expect(markup).toContain("Backend is offline");
    expect(markup).not.toContain("local process attached");
    expect(markup).not.toContain("Nightly contract validation");
    expect(markup).toContain("Select an authoritative run before sending a message.");
    expect(markup).not.toContain("workspace-punty");
    expect(markup).not.toContain("run-r0421");

    composition.selection.select("composerDraft", "/test ");
    composition.palette.open("test");
    const paletteMarkup = renderToStaticMarkup(<WorkbenchReactHost runtime={composition.runtime} layout={composition.layout} projections={store} scenario="live" />);
    expect(paletteMarkup).toContain("Select an authoritative workspace before invoking a Skill.");
    expect(paletteMarkup).toContain("Select an authoritative workspace before resolving or invoking a Skill.");
    expect(paletteMarkup).not.toContain("workspace-punty");

    const noSelection = createWorkbenchComposition({ projections: fixture.store, services: fixture.services, viewport: environment.viewport });
    noSelection.palette.open("test");
    const noSelectionPalette = renderToStaticMarkup(<WorkbenchReactHost runtime={noSelection.runtime} layout={noSelection.layout} projections={fixture.store} scenario="live" />);
    expect(noSelectionPalette).toContain("workspace unavailable");
    expect(noSelectionPalette).toContain('title="Select an authoritative workspace"');
    expect(noSelectionPalette).toContain("Select an authoritative workspace before resolving or invoking a Skill.");
    const noSelectionSkills = noSelection.runtime.mountConfigurationPage("skills");
    const noSelectionSkillsMarkup = renderToStaticMarkup(<>{noSelectionSkills.output}</>);
    expect(noSelectionSkillsMarkup).toContain("Select an authoritative workspace before changing Skill lifecycle status.");
    expect(noSelectionSkillsMarkup).toContain('title="Select an authoritative workspace"');
    expect(noSelectionSkillsMarkup).toMatch(/role="switch"[^>]*disabled=""/);

    const cron = composition.runtime.mountConfigurationPage("cron");
    const cronMarkup = renderToStaticMarkup(<>{cron.output}</>);
    expect(cronMarkup).toContain("No authoritative schedules loaded");
    expect(cronMarkup).not.toContain("Weekly usage report");
  });

  it.each([8, 20, 100] as const)("keeps %i delegated agents in the projection for internal scrolling", (agentCount) => {
    const fixture = createWorkbenchFixture({ agentCount });
    expect(fixture.store.read<readonly unknown[]>("agents")?.data).toHaveLength(agentCount);
  });
});

function collectNodeTypes(node: ResolvedLayoutNode<ReactNode>, result = new Set<string>()): Set<string> {
  result.add(node.type);
  if (node.type === "split" || node.type === "stack") for (const child of node.children) collectNodeTypes(child, result);
  if (node.type === "tabs") for (const tab of node.tabs) collectNodeTypes(tab.node, result);
  if (node.type === "overlay-slot") { collectNodeTypes(node.base, result); for (const overlay of node.overlays) collectNodeTypes(overlay, result); }
  if (node.type === "conditional" && node.active !== undefined) collectNodeTypes(node.active, result);
  return result;
}

function findWidget(node: ResolvedLayoutNode<ReactNode>, widgetId: string): Extract<ResolvedLayoutNode<ReactNode>, { readonly type: "widget" }> | undefined {
  if (node.type === "widget") return node.source.widgetId === widgetId ? node : undefined;
  if (node.type === "split" || node.type === "stack") return node.children.map((child) => findWidget(child, widgetId)).find(Boolean);
  if (node.type === "tabs") return node.tabs.map((tab) => findWidget(tab.node, widgetId)).find(Boolean);
  if (node.type === "overlay-slot") return findWidget(node.base, widgetId) ?? node.overlays.map((child) => findWidget(child, widgetId)).find(Boolean);
  return node.active === undefined ? undefined : findWidget(node.active, widgetId);
}

function findConditional(
  node: ResolvedLayoutNode<ReactNode>,
  id: string,
): Extract<ResolvedLayoutNode<ReactNode>, { readonly type: "conditional" }> | undefined {
  if (node.type === "conditional") {
    if (node.id === id) return node;
    return node.active === undefined ? undefined : findConditional(node.active, id);
  }
  if (node.type === "split" || node.type === "stack") return node.children.map((child) => findConditional(child, id)).find(Boolean);
  if (node.type === "tabs") return node.tabs.map((tab) => findConditional(tab.node, id)).find(Boolean);
  if (node.type === "overlay-slot") return findConditional(node.base, id) ?? node.overlays.map((child) => findConditional(child, id)).find(Boolean);
  return undefined;
}

function mountedContext(composition: ReturnType<typeof createWorkbenchComposition>, widgetId: string): WidgetContext {
  const node = findWidget(composition.layout.root, widgetId);
  if (node === undefined) throw new Error(`Expected ${widgetId} in the resolved layout`);
  const mount = composition.runtime.mountWidget(node);
  if (!("context" in mount)) throw new Error(`Expected ${widgetId} to mount`);
  return mount.context;
}

async function dispatchResult<T>(context: WidgetContext, type: string, payload: Readonly<Record<string, JsonValue>>): Promise<T> {
  const outcome = await context.dispatch({ type, payload });
  if ("message" in outcome) throw new Error(outcome.message);
  if (outcome.value === undefined) throw new Error(`${type} returned no value`);
  return outcome.value as unknown as T;
}

function neverContext(): never { throw new Error("Expected a mounted task widget context"); }
