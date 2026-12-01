import { type ReactElement, type ReactNode } from "react";
import {
  HOOK_LIFECYCLE_COMMAND_IDS,
  PROJECTION_KEYS,
  REASONING_EFFORTS,
  RUN_COMMAND_IDS,
  SHELL_COMMAND_IDS,
  SKILL_LIFECYCLE_COMMAND_IDS,
  WORKSPACE_COMMAND_IDS,
  type EventSubscription,
  type InteractiveSessionOpener,
  type JsonValue,
  type ProjectionHealth,
  type ProjectionReader,
  type ReasoningEffort,
  type ServiceCatalog,
} from "@punty/app-contracts";
import {
  WorkbenchRegistries,
  WorkbenchRuntime,
  type LayoutEnvironment,
  type LayoutManifest,
  type LayoutPresetRegistration,
  type TranscriptBlock,
  type UiCapability,
  type WidgetContext,
  type WidgetLocalStateStore,
  type WidgetRegistration,
} from "@punty/widget-runtime";
import { CompactTasksWidget, BrandWidget, DelegatedAgentsWidget, RunningShellsWidget, TasksWidget, TelemetryWidget, TopologyWidget } from "./widgets/operations.tsx";
import { ApprovalTranscriptBlock, CompactTextTranscriptBlock, ComposerWidget, FailureTranscriptBlock, InferenceControlsWidget, SkillPaletteWidget, TURN_MODES, TextTranscriptBlock, ToolTranscriptBlock, TranscriptWidget, UnknownTranscriptBlock } from "./widgets/conversation.tsx";
import { TerminalWidget } from "./widgets/terminal.tsx";
import { AgentsPage, ConversationsWidget, CronPage, HooksPage, KnowledgePage, SettingsPage, SkillsPage, ToolsPage, WorkspaceWidget } from "./widgets/resources.tsx";
import { HookEditorWidget, SkillEditorWidget } from "./widgets/lifecycle-editors.tsx";
import { registerLifecycleCommands } from "./lifecycle-commands.ts";
import {
  WorkbenchLocalStateStore,
  WorkbenchNavigation,
  WorkbenchNotifications,
  WorkbenchPalette,
  WorkbenchSelection,
  WorkbenchTelemetry,
  createAccessibilityService,
  createThemeService,
} from "./model.ts";

export type WorkbenchWidgetOutput = ReactNode;
export type WorkbenchRegistriesType = WorkbenchRegistries<ReactNode, ReactElement, ReactElement, ReactElement, ReactElement>;

const SKILL_EDITOR_COMMANDS = Object.freeze(Object.values(SKILL_LIFECYCLE_COMMAND_IDS));
const HOOK_EDITOR_COMMANDS = Object.freeze(Object.values(HOOK_LIFECYCLE_COMMAND_IDS));

/**
 * Actions only the embedding host can perform, because they rebind projections
 * rather than call a service. Commands that need one are registered either way:
 * without a host action they fail with the exact reason, so a control can never
 * be enabled and silently inert.
 */
export interface WorkbenchHostActions {
  /** Rebinds every workspace-scoped projection; resolves with the bound run. */
  readonly selectWorkspace?: (workspaceId: string) => Promise<string | undefined> | string | undefined | void;
  /** Re-reads the workspace-scoped projections from the control plane. */
  readonly reloadWorkspace?: () => Promise<void> | void;
  /**
   * Attaches an interactive sandbox terminal over the control plane's one
   * WebSocket route. Only the embedding host can create it — the credential
   * that authorizes the upgrade never reaches this code — so a host without one
   * omits it and every terminal control states that reason.
   */
  readonly openShellSession?: InteractiveSessionOpener;
}

export interface WorkbenchCompositionOptions {
  readonly projections: ProjectionReader;
  readonly services: ServiceCatalog;
  readonly events?: EventSubscription;
  readonly fixture?: boolean;
  readonly initialConfigurationPage?: "tools" | "knowledge" | "skills" | "agents" | "hooks" | "cron" | "settings";
  readonly viewport?: { readonly width: number; readonly height: number };
  /** Overrides platform defaults without changing the registered shell manifest. */
  readonly featureFlags?: LayoutEnvironment["featureFlags"];
  readonly workspaceId?: string;
  readonly runId?: string;
  /** Injects durable widget-local state for alternate hosts and deterministic tests. */
  readonly localStateStore?: WidgetLocalStateStore;
  readonly hostActions?: WorkbenchHostActions;
}

export interface WorkbenchComposition {
  readonly registries: WorkbenchRegistriesType;
  readonly runtime: WorkbenchRuntime<ReactNode, ReactElement>;
  readonly layout: ReturnType<WorkbenchRuntime<ReactNode, ReactElement>["resolvePreset"]>;
  readonly selection: WorkbenchSelection;
  readonly palette: WorkbenchPalette;
  readonly notifications: WorkbenchNotifications;
}

export function createWorkbenchComposition(options: WorkbenchCompositionOptions): WorkbenchComposition {
  const registries = new WorkbenchRegistries<ReactNode, ReactElement, ReactElement, ReactElement, ReactElement>();
  const selection = new WorkbenchSelection({
    ...(options.workspaceId === undefined ? {} : { workspaceId: options.workspaceId }),
    ...(options.runId === undefined ? {} : { runId: options.runId }),
    ...(options.fixture ? { composerDraft: "Ask Sentry to review the workspace mount rules and report any path-escape risks." } : {}),
  });
  const palette = new WorkbenchPalette();
  const notifications = new WorkbenchNotifications();
  registerTranscriptRenderers(registries);
  registerWidgets(registries, options.hostActions ?? {});
  registerConfigurationPages(registries);
  registerCommands(registries, options.fixture ?? false, options.hostActions ?? {});
  registerPlatformContributions(registries);
  registerSkillCommands(registries, options.projections);
  const initialPage = options.initialConfigurationPage ?? "tools";
  registries.layoutPresets.register(createDefaultLayoutPreset(registries, initialPage));
  registries.layoutPresets.register(createFocusLayoutPreset());
  palette.setItems(registries.skillCommands.list().map((command) => Object.freeze({
    id: command.id,
    title: `${command.command} · ${command.title}`,
    description: command.description,
    keywords: Object.freeze([command.skillId, command.command]),
    ...(command.enabled ? {} : { disabledReason: command.unavailableReason ?? "Skill unavailable" }),
  })));
  const runtime = new WorkbenchRuntime(registries, {
    projections: options.projections,
    services: options.services,
    events: options.events ?? noEvents,
    navigation: new WorkbenchNavigation(),
    selection,
    localStateStore: options.localStateStore ?? new WorkbenchLocalStateStore(),
    theme: createThemeService(),
    palette,
    notifications,
    telemetry: new WorkbenchTelemetry(),
    accessibility: createAccessibilityService(),
  });
  const environment: LayoutEnvironment = Object.freeze({
    featureFlags: Object.freeze({
      "feature.skill-palette": true,
      "feature.configuration": true,
      ...options.featureFlags,
    }),
    projectionHealth: projectionHealth(options.projections),
    capabilities: new Set(["overlay.skill-palette", "notifications.show"]),
    viewport: Object.freeze(options.viewport ?? { width: 1600, height: 900 }),
  });
  const layout = runtime.resolvePreset("layout.lumen-slate-workbench", environment);
  return Object.freeze({ registries, runtime, layout, selection, palette, notifications });
}

export function createAlternateTaskRegistration(): WidgetRegistration<ReactNode> {
  return widget("workbench.tasks", "Task queue", "tasks", [PROJECTION_KEYS.tasks], [], (context) => <CompactTasksWidget context={context} />, "2.0.0");
}

export function createAlternateTranscriptRenderer() {
  return Object.freeze({ id: "transcript.text", version: "2.0.0", priority: 100, supports: (block: TranscriptBlock) => block.kind.startsWith("text."), render: (block: TranscriptBlock) => <CompactTextTranscriptBlock block={block} /> });
}

export function createAlternateConfigurationPage(): WidgetRegistration<ReactNode> {
  return widget("configuration.skills", "Skills diagnostics", "configuration", [PROJECTION_KEYS.skills], [], (context) => <section aria-label="Alternate Skills page"><SkillsPage context={context} /></section>, "2.0.0", ["selection"], [SKILL_LIFECYCLE_COMMAND_IDS.setStatus]);
}

export function createAlternateSkillEditorRegistration(): WidgetRegistration<ReactNode> {
  return widget("workbench.skill-editor", "Alternate Skill editor", "overlay", [PROJECTION_KEYS.skills], [], () => <section role="dialog" aria-label="Alternate Skill editor">Replaceable Skill editor</section>, "2.0.0");
}

export function createAlternateHookEditorRegistration(): WidgetRegistration<ReactNode> {
  return widget("workbench.hook-editor", "Alternate Hook editor", "overlay", [PROJECTION_KEYS.hooks], [], () => <section role="dialog" aria-label="Alternate Hook editor">Replaceable Hook editor</section>, "2.0.0");
}

export function createFocusLayoutPreset(): LayoutPresetRegistration {
  const manifest: LayoutManifest = Object.freeze({
    schemaVersion: 2,
    layoutId: "layout.focus-transcript",
    presetVersion: "1.0.0",
    root: Object.freeze({ type: "widget", id: "focus-transcript", widgetId: "workbench.transcript", instanceId: "focus.transcript" }),
  });
  return Object.freeze({ id: manifest.layoutId, version: manifest.presetVersion, title: "Focus transcript", manifest });
}

function registerWidgets(registries: WorkbenchRegistriesType, hostActions: WorkbenchHostActions): void {
  const openShellSession = hostActions.openShellSession;
  const entries: readonly WidgetRegistration<ReactNode>[] = [
    widget("workbench.brand", "Punty", "shell", [], [], () => <BrandWidget />),
    widget("workbench.tasks", "Tasks", "operations", [PROJECTION_KEYS.tasks], ["tasks"], (context) => <TasksWidget context={context} />, "1.0.0", ["selection"]),
    widget("workbench.delegated-agents", "Delegated Agents", "operations", [PROJECTION_KEYS.agents], ["agents"], (context) => <DelegatedAgentsWidget context={context} />, "1.0.0", ["selection"]),
    widget("workbench.topology", "Topology", "operations", [PROJECTION_KEYS.agents], [], (context) => <TopologyWidget context={context} />),
    widget("workbench.running-shells", "Managed Running Shells", "operations", [PROJECTION_KEYS.processes, PROJECTION_KEYS.agents], [], (context) => <RunningShellsWidget context={context} attachable={openShellSession !== undefined} />, "1.0.0", ["selection"], [SHELL_COMMAND_IDS.close]),
    widget("workbench.telemetry", "Telemetry", "operations", [PROJECTION_KEYS.telemetry], [], (context) => <TelemetryWidget context={context} />),
    widget("workbench.transcript", "Transcript", "conversation", [PROJECTION_KEYS.workspaces, PROJECTION_KEYS.runs, PROJECTION_KEYS.transcript], [], (context) => <TranscriptWidget context={context} renderers={registries.transcriptRenderers} />, "1.0.0", ["selection"], ["approval.decide"]),
    widget("workbench.inference-controls", "Inference controls", "conversation", [PROJECTION_KEYS.models, PROJECTION_KEYS.runs], ["models", "runs"], (context) => <InferenceControlsWidget context={context} />, "1.0.0", ["selection", "notifications.show"], [RUN_COMMAND_IDS.setRoute]),
    widget("workbench.composer", "Composer", "conversation", [PROJECTION_KEYS.skills, PROJECTION_KEYS.workspaces, PROJECTION_KEYS.runs, PROJECTION_KEYS.gitWorkspaces], ["skills"], (context) => <ComposerWidget context={context} skillCommands={registries.skillCommands} />, "1.0.0", ["selection", "notifications.show"], ["skill.invoke", "message.send", WORKSPACE_COMMAND_IDS.confirmGitActivation, WORKSPACE_COMMAND_IDS.reload]),
    widget("workbench.terminal", "Terminal", "conversation", [PROJECTION_KEYS.processes], ["interactiveSessions"], (context) => <TerminalWidget context={context} {...(openShellSession === undefined ? {} : { openSession: openShellSession })} />, "1.0.0", ["selection"], [WORKSPACE_COMMAND_IDS.reload]),
    widget("workbench.workspace", "Workspace", "resources", [PROJECTION_KEYS.workspaces, PROJECTION_KEYS.workspaceTree, PROJECTION_KEYS.gitWorkspaces], ["gitWorkspaces"], (context) => <WorkspaceWidget context={context} />, "1.0.0", ["selection"], [WORKSPACE_COMMAND_IDS.select, WORKSPACE_COMMAND_IDS.reload, WORKSPACE_COMMAND_IDS.confirmGitActivation]),
    widget("workbench.conversations", "Conversations", "resources", [PROJECTION_KEYS.conversations], ["runs"], (context) => <ConversationsWidget context={context} />, "1.0.0", ["selection"], ["run.start"]),
    widget("workbench.skill-palette", "Skill command palette", "overlay", [PROJECTION_KEYS.skills], ["skills"], (context) => <SkillPaletteWidget context={context} skillCommands={registries.skillCommands} />, "1.0.0", ["selection"]),
    widget("workbench.skill-editor", "Skill lifecycle editor", "overlay", [PROJECTION_KEYS.skills], ["skills"], (context) => <SkillEditorWidget context={context} />, "1.0.0", ["selection", "notifications.show"], SKILL_EDITOR_COMMANDS),
    widget("workbench.hook-editor", "Hook lifecycle editor", "overlay", [PROJECTION_KEYS.hooks], ["hooks"], (context) => <HookEditorWidget context={context} />, "1.0.0", ["selection", "notifications.show"], HOOK_EDITOR_COMMANDS),
  ];
  registries.widgets.registerAll(entries);
}

function registerConfigurationPages(registries: WorkbenchRegistriesType): void {
  const pages = [
    config("tools", "Tools", 10, [PROJECTION_KEYS.tools, PROJECTION_KEYS.models], ["tools", "models"], (context) => <ToolsPage context={context} />),
    config("knowledge", "KB", 20, [], [], () => <KnowledgePage />),
    config("skills", "Skills", 30, [PROJECTION_KEYS.skills], [], (context) => <SkillsPage context={context} />, ["selection"], [SKILL_LIFECYCLE_COMMAND_IDS.setStatus]),
    config("agents", "Agents", 40, [PROJECTION_KEYS.agents], ["agents"], (context) => <AgentsPage context={context} />),
    config("hooks", "Hooks", 50, [PROJECTION_KEYS.hooks], [], (context) => <HooksPage context={context} />, ["selection"], [HOOK_LIFECYCLE_COMMAND_IDS.setEnabled]),
    config("cron", "Cron", 60, [], [], () => <CronPage />),
    config("settings", "Settings", 70, [], [], () => <SettingsPage />),
  ] as const;
  for (const page of pages) {
    registries.widgets.register(page.widget);
    registries.configurationPages.register(page);
  }
}

function registerTranscriptRenderers(registries: WorkbenchRegistriesType): void {
  registries.transcriptRenderers.registerAll([
    { id: "transcript.approval", version: "1.0.0", priority: 300, supports: (block) => block.kind === "approval", render: (block, context) => <ApprovalTranscriptBlock block={block} context={context} /> },
    { id: "transcript.failure", version: "1.0.0", priority: 250, supports: (block) => block.kind === "failure", render: (block) => <FailureTranscriptBlock block={block} /> },
    { id: "transcript.tool-result", version: "1.0.0", priority: 200, supports: (block) => block.kind === "tool.result" || block.kind === "tool.call", render: (block) => <ToolTranscriptBlock block={block} /> },
    { id: "transcript.text", version: "1.0.0", priority: 100, supports: (block) => block.kind.startsWith("text."), render: (block) => <TextTranscriptBlock block={block} /> },
    { id: "transcript.fallback", version: "1.0.0", priority: -100, supports: () => true, render: (block) => <UnknownTranscriptBlock block={block} /> },
  ]);
  registries.artifactRenderers.register({ id: "artifact.download", version: "1.0.0", priority: 10, isolation: "download-only", supports: () => true, render: (artifact) => <a href="#" onClick={(event) => event.preventDefault()}>Download {artifact.id}</a> });
}

const HOST_REBIND_UNAVAILABLE = "This host does not rebind workspace-scoped projections, so the workspace cannot be switched here.";
const HOST_RELOAD_UNAVAILABLE = "This host does not expose a projection reload, so the workspace tree cannot be re-read here.";

function registerCommands(registries: WorkbenchRegistriesType, fixture: boolean, hostActions: WorkbenchHostActions): void {
  registerLifecycleCommands(registries.commands);
  registries.commands.registerAll([
    {
      id: WORKSPACE_COMMAND_IDS.select, version: "1.0.0", title: "Select active workspace", description: "Rebinds files, conversations, configuration and the transcript to another authoritative workspace.",
      async execute(command) {
        if (!isRecord(command.payload) || typeof command.payload.workspaceId !== "string" || command.payload.workspaceId.trim().length === 0) return failure("workspace.select.invalid", "Workspace selection requires an exact workspaceId.");
        const rebind = hostActions.selectWorkspace;
        if (rebind === undefined) return failure("workspace.select.unavailable", HOST_REBIND_UNAVAILABLE);
        try {
          const runId = await rebind(command.payload.workspaceId);
          return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-workspace-select" : `workspace-select-${command.payload.workspaceId}`, value: Object.freeze({ workspaceId: command.payload.workspaceId, ...(typeof runId === "string" ? { runId } : {}) }) });
        } catch (error) { return failure("workspace.select.failed", error instanceof Error ? error.message : "Workspace rebinding failed"); }
      },
    },
    {
      id: WORKSPACE_COMMAND_IDS.reload, version: "1.0.0", title: "Reload workspace projections", description: "Re-reads the workspace-scoped projections from the control plane.",
      async execute() {
        const reload = hostActions.reloadWorkspace;
        if (reload === undefined) return failure("workspace.reload.unavailable", HOST_RELOAD_UNAVAILABLE);
        try {
          await reload();
          return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-workspace-reload" : `workspace-reload-${Date.now()}`, value: Object.freeze({ reloaded: true }) });
        } catch (error) { return failure("workspace.reload.failed", error instanceof Error ? error.message : "Workspace reload failed"); }
      },
    },
    {
      id: WORKSPACE_COMMAND_IDS.confirmGitActivation, version: "1.0.0", title: "Confirm Git activation", description: "Records the durable operator trust decision the agent factory requires before it may place a workspace under Git authority.",
      async execute(command, execution) {
        if (!isRecord(command.payload) || typeof command.payload.workspaceId !== "string" || command.payload.workspaceId.trim().length === 0) return failure("workspace.trust.invalid", "Git activation requires an exact workspaceId.");
        try {
          const workspace = await execution.services.workspaces.setTrust(command.payload.workspaceId, "trusted", "Operator confirmed Git activation for this workspace from the desktop workbench");
          return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-workspace-trust" : `workspace-trust-${workspace.id}`, value: workspace as unknown as JsonValue });
        } catch (error) { return failure("workspace.trust.unavailable", error instanceof Error ? error.message : "Workspace trust decision unavailable"); }
      },
    },
    {
      id: "skill.invoke", version: "1.0.0", title: "Invoke exact Skill", description: "Dispatch an immutable Skill ID through SkillService.",
      async execute(command, execution) {
        if (!isRecord(command.payload) || typeof command.payload.workspaceId !== "string" || typeof command.payload.skillId !== "string" || !isRecord(command.payload.input)) return failure("skill.command.invalid", "Skill command requires workspaceId, skillId and input.");
        try {
          const invocation = await execution.services.skills.invoke(command.payload.workspaceId, command.payload.skillId, command.payload.input);
          return Object.freeze({ status: "accepted" as const, correlationId: invocation.correlationId, value: invocation as unknown as JsonValue });
        } catch (error) { return failure("skill.invoke.unavailable", error instanceof Error ? error.message : "Skill invocation unavailable"); }
      },
    },
    {
      id: RUN_COMMAND_IDS.setRoute, version: "1.0.0", title: "Set run model route",
      description: "Repoints a run's logical model profile and optional exact provider:model route through RunService, between turns.",
      async execute(command, execution) {
        if (!isRecord(command.payload) || typeof command.payload.runId !== "string" || typeof command.payload.modelProfile !== "string") return failure("run.route.invalid", "Run route change requires a runId and a modelProfile.");
        const modelProfile = command.payload.modelProfile.trim();
        const rawSelection = command.payload.modelSelection;
        if (rawSelection !== undefined && typeof rawSelection !== "string") return failure("run.route.invalid", "modelSelection must be an exact provider:model route or omitted.");
        const modelSelection = rawSelection?.trim();
        if (modelProfile.length === 0 || modelProfile.length > 200) return failure("run.route.invalid", "The control plane requires a logical model profile of 1-200 characters.");
        // The inversion guard. `model_profile` is a logical profile; an exact
        // provider:model route belongs in `model_selection`, and swapping them
        // is the single most common error against this API.
        if (modelProfile.includes(":")) return failure("run.route.invalid", `${modelProfile} is an exact route, not a logical profile: send it as modelSelection and choose the profile that route serves.`);
        if (modelSelection !== undefined && !/^[^:]+:.+$/.test(modelSelection)) return failure("run.route.invalid", `${modelSelection} is not an exact provider:model route.`);
        try {
          const run = await execution.services.runs.updateRoute(command.payload.runId, Object.freeze({ modelProfile, ...(modelSelection === undefined || modelSelection.length === 0 ? {} : { modelSelection }) }));
          return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-run-route" : `run-route-${run.id}`, value: run as unknown as JsonValue });
        } catch (error) { return failure("run.route.rejected", error instanceof Error ? error.message : "The control plane refused the model route change"); }
      },
    },
    {
      id: RUN_COMMAND_IDS.start, version: "1.0.0", title: "Start run", description: "Create an authoritative run in the selected workspace through RunService.",
      async execute(command, execution) {
        if (!isRecord(command.payload) || typeof command.payload.workspaceId !== "string" || typeof command.payload.title !== "string") return failure("run.command.invalid", "Run start requires a workspaceId and a title.");
        const title = command.payload.title.trim();
        if (title.length === 0 || title.length > 200) return failure("run.command.invalid", "The control plane requires a run title of 1-200 characters.");
        try {
          const run = await execution.services.runs.start(command.payload.workspaceId, Object.freeze({ title }));
          return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-run-start" : `run-start-${run.id}`, value: run as unknown as JsonValue });
        } catch (error) { return failure("run.start.unavailable", error instanceof Error ? error.message : "Run creation unavailable"); }
      },
    },
    // The turn mode is an authoritative per-message policy the control plane
    // accepts; the composer previously hardcoded `execute` and the Mode select
    // changed nothing.
    { id: "message.send", version: "1.0.0", title: "Send message", async execute(command, execution) { if (!isRecord(command.payload) || typeof command.payload.runId !== "string" || typeof command.payload.content !== "string") return failure("message.command.invalid", "Message command requires runId and content."); const mode = command.payload.mode; if (mode !== undefined && !TURN_MODES.includes(mode as (typeof TURN_MODES)[number])) return failure("message.command.invalid", `Message mode must be one of ${TURN_MODES.join(", ")}.`); const reasoningEffort = command.payload.reasoningEffort; if (reasoningEffort !== undefined && !REASONING_EFFORTS.includes(reasoningEffort as ReasoningEffort)) return failure("message.command.invalid", `Reasoning level must be one of ${REASONING_EFFORTS.join(", ")}.`); try { const result = await execution.services.transcript.send(command.payload.runId, command.payload.content, { ...(mode === undefined ? {} : { mode: mode as (typeof TURN_MODES)[number] }), ...(reasoningEffort === undefined ? {} : { reasoningEffort: reasoningEffort as ReasoningEffort }) }); return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-message" : `message-${result.queuedAt}`, value: result as unknown as JsonValue }); } catch (error) { return failure("message.send.unavailable", error instanceof Error ? error.message : "Message dispatch unavailable"); } } },
    { id: "approval.decide", version: "1.0.0", title: "Decide approval", async execute(command, execution) { if (!isRecord(command.payload) || typeof command.payload.approvalId !== "string" || (command.payload.decision !== "approve" && command.payload.decision !== "deny")) return failure("approval.command.invalid", "Approval command requires an approvalId and decision."); try { const result = await execution.services.approvals.decide(command.payload.approvalId, command.payload.decision); return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-approval" : `approval-${command.payload.approvalId}`, value: result as JsonValue }); } catch (error) { return failure("approval.decide.unavailable", error instanceof Error ? error.message : "Approval decision unavailable"); } } },
    {
      id: SHELL_COMMAND_IDS.close, version: "1.0.0", title: "Stop managed shell",
      description: "Ends an interactive sandbox session and removes its container through DELETE /api/v1/workspaces/{id}/pty/sessions/{session_id}.",
      async execute(command, execution) {
        if (!isRecord(command.payload) || typeof command.payload.processId !== "string" || !command.payload.processId.trim()) return failure("shell.close.invalid", "Stopping a managed shell requires the exact session id.");
        // Workspace scoped by the route itself: a session id alone cannot name
        // the resource, and the control plane answers 404 for a session that
        // belongs to another workspace.
        const workspaceId = typeof command.payload.workspaceId === "string" && command.payload.workspaceId.trim().length > 0 ? command.payload.workspaceId : undefined;
        if (workspaceId === undefined) return failure("shell.close.invalid", "Stopping a managed shell requires the workspace that owns the session.");
        try {
          await execution.services.interactiveSessions.close(workspaceId, command.payload.processId);
          return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-shell-close" : `shell-close-${command.payload.processId}`, value: Object.freeze({ sessionId: command.payload.processId, state: "closed" }) });
        } catch (error) { return failure("shell.close.unavailable", error instanceof Error ? error.message : "Interactive session close is unavailable"); }
      },
    },
    { id: "process.stop", version: "1.0.0", title: "Stop managed process", async execute(command, execution) { if (!isRecord(command.payload) || typeof command.payload.processId !== "string" || !command.payload.processId.trim()) return failure("process.command.invalid", "Process stop requires a processId."); try { await execution.services.processes.requestStop(command.payload.processId); return Object.freeze({ status: "accepted" as const, correlationId: fixture ? "fixture-process-stop" : `process-stop-${command.payload.processId}`, value: Object.freeze({ processId: command.payload.processId, state: "stop-requested" }) }); } catch (error) { return failure("process.stop.unavailable", error instanceof Error ? error.message : "Process stop unavailable"); } } },
  ]);
}

function registerSkillCommands(registries: WorkbenchRegistriesType, projections: ProjectionReader): void {
  const skills = projections.read<{ readonly skills: readonly { readonly id: string; readonly version: string; readonly command: `/${string}`; readonly aliases: readonly `/${string}`[]; readonly title: string; readonly description: string; readonly enabled: boolean; readonly eligible: boolean; readonly unavailableReason?: string; readonly collision: boolean; readonly scope: string }[] }>(PROJECTION_KEYS.skills)?.data?.skills ?? [];
  registries.skillCommands.registerAll(skills.map((skill) => {
    const command = (skill.collision ? `/skill:${skill.scope}/${skill.command.slice(1)}` : skill.command) as `/${string}`;
    return Object.freeze({ id: `skill-command.${skill.id}`, version: skill.version, command, skillId: skill.id, title: skill.title, description: skill.description, aliases: Object.freeze([skill.command, ...skill.aliases]), enabled: skill.enabled && skill.eligible, ...(skill.unavailableReason === undefined ? {} : { unavailableReason: skill.unavailableReason }) });
  }));
}

function registerPlatformContributions(registries: WorkbenchRegistriesType): void {
  for (let index = 1; index <= 8; index++) registries.icons.register({ id: `worker.${index}`, version: "1.0.0", accessibleLabel: `Worker color ${index}`, render: () => <i className={`wb-registry-icon wb-accent-${index}`} /> });
  registries.hookContributions.register({ id: "hook-ui.trust-status", version: "1.0.0", hookId: "hook-trust", lifecyclePoint: "workspace.before_trust", slotId: "workspace.status", order: 10, render: () => <span>Trust enforced</span> });
  const snapshot = createThemeService().current();
  registries.themes.register({ id: "lumen-slate", version: "1.0.0", title: "Lumen Slate", snapshot, cssEntry: "@punty/workbench-widgets/styles.css" });
}

function createDefaultLayoutPreset(registries: WorkbenchRegistriesType, initialPage: string): LayoutPresetRegistration {
  const configurationTabs = registries.configurationPages.ordered().map((page) => Object.freeze({ id: page.id, title: page.title, node: Object.freeze({ type: "widget" as const, id: `configuration-page-${page.id}`, widgetId: page.widget.id, instanceId: `configuration.${page.id}` }) }));
  const manifest: LayoutManifest = Object.freeze({ schemaVersion: 2, layoutId: "layout.lumen-slate-workbench", presetVersion: "1.0.0", root: Object.freeze({
    type: "overlay-slot", id: "workbench-root", slotId: "workbench.overlays",
    base: Object.freeze({ type: "split", id: "workbench-columns", direction: "horizontal", children: Object.freeze([
      Object.freeze({ type: "stack", id: "left-operations", direction: "vertical", size: 332, minSize: 275, children: Object.freeze([
        leaf("brand", "workbench.brand", 0.32, 52), leaf("tasks", "workbench.tasks", 1.05, 126), leaf("delegated-agents", "workbench.delegated-agents", 1.18, 156), leaf("topology", "workbench.topology", 0.72, 82), leaf("running-shells", "workbench.running-shells", 1.06, 132), leaf("telemetry", "workbench.telemetry", 0.78, 98),
      ]) }),
      Object.freeze({ type: "stack", id: "center-workspace", direction: "vertical", size: 1, minSize: 720, children: Object.freeze([
        // The composer row is content-sized in CSS; these declare its intrinsic
        // minimum (input 56 + action row 32 + chrome 2 + slot gutter 20).
        leaf("transcript", "workbench.transcript", 1, 300), leaf("inference-controls", "workbench.inference-controls", 42, 38), leaf("composer", "workbench.composer", 110, 110), leaf("terminal", "workbench.terminal", 210, 180),
      ]) }),
      Object.freeze({ type: "stack", id: "right-resources", direction: "vertical", size: 360, minSize: 310, children: Object.freeze([
        leaf("workspace", "workbench.workspace", 1.04, 228),
        leaf("conversations", "workbench.conversations", 0.78, 166),
        Object.freeze({
          type: "conditional",
          id: "configuration-condition",
          size: 1.18,
          minSize: 260,
          condition: Object.freeze({ kind: "feature-flag", flag: "feature.configuration" }),
          whenTrue: Object.freeze({ type: "tabs", id: "configuration-notebook", size: 1.18, minSize: 260, tabs: Object.freeze(configurationTabs), defaultActiveTabId: initialPage }),
        }),
      ]) }),
    ]) }),
    overlays: Object.freeze([
      Object.freeze({ type: "conditional", id: "skill-palette-condition", condition: Object.freeze({ kind: "feature-flag", flag: "feature.skill-palette" }), whenTrue: leaf("skill-palette", "workbench.skill-palette", 1, 0) }),
      leaf("skill-editor", "workbench.skill-editor", 1, 0),
      leaf("hook-editor", "workbench.hook-editor", 1, 0),
    ]),
  }) });
  return Object.freeze({ id: manifest.layoutId, version: manifest.presetVersion, title: "Lumen Slate workbench", description: "Three-column recursive operator workbench", manifest });
}

function leaf(id: string, widgetId: string, size: number, minSize: number) { return Object.freeze({ type: "widget" as const, id, widgetId, instanceId: `workbench.${id}`, size, minSize }); }

function widget(id: string, title: string, category: string, projections: readonly string[], services: readonly (keyof ServiceCatalog)[], create: (context: WidgetContext) => ReactNode, version = "1.0.0", capabilities: readonly UiCapability[] = [], commands: readonly string[] = []): WidgetRegistration<ReactNode> {
  return Object.freeze({ id, version, descriptor: Object.freeze({ id, version, title, icon: `${category}.default`, category, minSize: Object.freeze({ width: 0, height: 0 }), requiredProjections: Object.freeze([...projections]), requiredServices: Object.freeze([...services]), commands: Object.freeze([...commands]), capabilities: Object.freeze([...capabilities]), compatibility: Object.freeze({ runtime: "^1.0.0" }) }), factory: Object.freeze({ create }) });
}

function config(id: string, title: string, order: number, projections: readonly string[], services: readonly (keyof ServiceCatalog)[], create: (context: WidgetContext) => ReactNode, capabilities: readonly UiCapability[] = [], commands: readonly string[] = []) {
  return Object.freeze({ id, version: "1.0.0", title, icon: `configuration.${id}`, order, widget: widget(`configuration.${id}`, title, "configuration", projections, services, create, "1.0.0", capabilities, commands) });
}

function projectionHealth(projections: ProjectionReader): Readonly<Record<string, ProjectionHealth>> {
  return Object.freeze(Object.fromEntries(Object.values(PROJECTION_KEYS).map((key) => [key, projections.read(key)?.health ?? "loading"])));
}

function failure(code: string, message: string) { return Object.freeze({ status: "failed" as const, code, message, retryable: true }); }
function isRecord(value: unknown): value is Record<string, JsonValue> { return value !== null && typeof value === "object" && !Array.isArray(value); }

const noEvents: EventSubscription = Object.freeze({ subscribe: () => () => undefined });
