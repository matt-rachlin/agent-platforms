# 04 — Hierarchical Modular Widget Architecture

## 1. Goal

The Electron application must be designed to improve continuously for years without turning into a monolithic dashboard.

Every major visual/interactive surface is a replaceable widget behind a stable contract. Layout is data. Backend access is mediated. State ownership is explicit. Visual components can be redesigned or replaced without rewriting unrelated domains.

## 2. Layered architecture

```text
Electron main process
  └─ secure preload / typed IPC
      └─ React application shell
          ├─ platform services
          ├─ application services and projection store
          ├─ command registry / keymap
          ├─ layout engine
          └─ widget registry
              └─ WidgetHost
                  └─ concrete widget tree
```

Widgets never import Electron IPC, fetch, EventSource, WebSocket, filesystem or Git APIs directly.

## 3. Layout tree

The shell renders a versioned serializable tree:

```text
WorkbenchLayout
├─ Split(horizontal)
│  ├─ Stack(left-operations)
│  │  ├─ Widget(tasks)
│  │  ├─ Widget(delegated-agents)
│  │  ├─ Widget(topology)
│  │  ├─ Widget(running-shells)
│  │  └─ Widget(telemetry)
│  ├─ Stack(center-workspace)
│  │  ├─ Widget(transcript)
│  │  ├─ Widget(inference-controls)
│  │  ├─ Widget(composer)
│  │  └─ Widget(terminal)
│  └─ Stack(right-resources)
│     ├─ Widget(workspace-browser)
│     ├─ Widget(conversations)
│     └─ Tabs(configuration-notebook)
└─ overlays/popovers
```

Nodes:

- `split`;
- `stack`;
- `tabs`;
- `widget`;
- `overlay-slot`;
- `conditional`.

Each layout version has migrations. Invalid or missing widgets render a recoverable placeholder, not a blank app.

## 4. Widget contract

Each widget exports a descriptor and factory.

```ts
interface WidgetDescriptor {
  id: string;
  version: string;
  title: string;
  icon: IconId;
  category: string;
  minSize: { width: number; height: number };
  preferredRegion?: string;
  requiredProjections: ProjectionKey[];
  commands: CommandId[];
  settingsSchema?: JsonSchema;
  stateSchema?: JsonSchema;
  migrations?: WidgetMigration[];
  slots?: SlotDescriptor[];
  capabilities?: UiCapability[];
}

interface WidgetFactory {
  create(ctx: WidgetContext): ReactElement;
}
```

`WidgetContext` supplies:

- scoped view models/selectors;
- typed command dispatcher;
- event subscription abstraction;
- navigation and selection service;
- widget-local persisted state;
- theme/tokens;
- command palette;
- notifications;
- telemetry;
- accessibility helpers.

## 5. Registries

Required registries:

- `WidgetRegistry`;
- `ConfigurationPageRegistry`;
- `TranscriptRendererRegistry`;
- `ArtifactRendererRegistry`;
- `CommandRegistry`;
- `SkillCommandRegistry`;
- `HookUiContributionRegistry`;
- `IconRegistry`;
- `LayoutPresetRegistry`;
- `ThemeRegistry`.

The shell imports registries, not concrete domain widgets.

## 6. State ownership

### Backend-authoritative state

Workspaces, runs, tasks, agents, teams, skills, hooks, Git state, models, tools, approvals, processes, memory and artifacts.

### Application projection state

Normalized snapshots plus canonical event reduction, reconnect cursor and stale/degraded state.

### Navigation/selection state

Selected workspace, run, task, delegated agent, shell, file, conversation and configuration page.

### Widget-local state

Expansion, scroll, sort, filter, local draft and presentation preferences.

A widget cannot copy authoritative objects into private mutable state as a second truth.

## 7. Service boundaries

Widgets depend on typed interfaces such as:

```text
WorkspaceService
RunService
TaskService
AgentService
SkillService
HookService
GitWorkspaceService
ModelService
ToolService
ProcessService
ArtifactService
```

Services map to current backend APIs/events. Browser and Electron adapters implement the same interfaces where platform behavior differs.

## 8. Configuration notebook

Tools, KB, Skills, Agents, Hooks, Cron and Conf are registered configuration-page widgets.

Adding a page requires registration, not editing a giant tab switch.

Complex editors open in a larger editor workspace/dialog; do not compress full Skill, Agent or Hook editors into the narrow sidebar.

## 9. Transcript extensibility

Message rendering is selected by content block/event kind:

- user/agent/system text;
- model trace;
- tool call/result;
- approval;
- code/diff;
- table/chart;
- media;
- HTML artifact;
- unknown fallback.

Each renderer is independently testable and replaceable. Untrusted HTML never enters the main DOM.

## 10. Plugin posture

### Phase 1

Internal compile-time packages register widgets and renderers.

### Phase 2

Signed, versioned extension packages may contribute declarative widgets or isolated webviews after a security design review.

Do not expose arbitrary Node/Electron access to plugins.

## 11. Continuous evolution controls

- design tokens only; lint direct colors/spacing;
- Storybook or equivalent widget laboratory;
- visual snapshots for every widget/state;
- contract tests for replacement widgets;
- layout migrations;
- feature flags;
- deprecation lifecycle;
- API compatibility matrix;
- performance budgets;
- accessibility tests;
- architectural dependency rules.

## 12. Required repository structure

Adapt to the live repo, but preserve these boundaries:

```text
apps/electron/
apps/web/
packages/
├─ app-contracts/
├─ design-tokens/
├─ ui-primitives/
├─ widget-runtime/
├─ projection-store/
├─ platform-browser/
├─ platform-electron/
└─ widgets/
   ├─ tasks/
   ├─ delegated-agents/
   ├─ topology/
   ├─ running-shells/
   ├─ transcript/
   ├─ terminal/
   ├─ workspace/
   ├─ conversations/
   ├─ tools-page/
   ├─ knowledge-page/
   ├─ skills-page/
   ├─ agents-page/
   ├─ hooks-page/
   ├─ cron-page/
   └─ settings-page/
```

## 13. Acceptance

Prove replaceability by shipping at least one alternate implementation or test double for:

- Task List;
- Transcript renderer;
- Configuration page;
- layout preset.

Replacing one must require registry/layout changes only and must not change the application shell.
