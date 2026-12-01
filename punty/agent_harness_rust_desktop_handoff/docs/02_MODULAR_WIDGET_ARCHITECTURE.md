# 02 — Modular Widget Architecture

## 1. Objective

The interface must be easy to replace, rearrange, extend, or partially rewrite.

The architecture should allow a later team to:

- replace the Task List without touching the shell;
- replace the whole three-column workbench with another shell;
- add a new transcript renderer;
- add a new configuration page;
- add a second live topology view;
- expose the same widgets in another desktop window;
- move from one GPUI component library to another;
- add remote extensions without loading unstable Rust dynamic libraries.

## 2. Layering

```text
desktop domain contracts
        ↑
desktop services and read-model store
        ↑
widget contracts and registries
        ↑
reusable primitive components
        ↑
concrete workbench widgets
        ↑
layout shell / composition root
        ↑
GPUI platform adapter
```

Dependencies point inward. A widget may depend on contracts and reusable components, but not on another concrete widget.

## 3. Recommended crate boundaries

```text
apps/desktop
  main.rs
  app_composition.rs

crates/desktop_app
  application lifecycle
  windows
  command palette
  persistence coordinator

crates/desktop_shell
  layout model
  pane registry
  split/tab/stack containers
  layout persistence
  shell presets

crates/desktop_state
  actions
  read models
  reducers
  selectors
  subscriptions
  effect coordinator

crates/desktop_api
  generated or hand-written typed API client
  SSE client
  reconnect and cursor handling
  capabilities discovery

crates/desktop_theme
  tokens
  icon registry
  typography
  density
  theme loader

crates/desktop_components
  buttons, inputs, tabs, lists, trees, meters
  panel frames, headers, badges, cards
  virtual list and selection primitives

crates/desktop_widgets
  task list
  agent roster
  topology
  usage/activity
  transcript
  inference bar
  composer
  terminal
  workspace browser
  conversation browser
  configuration notebook

crates/desktop_artifacts
  message renderer registry
  artifact renderer registry
  HTML host abstraction

crates/desktop_terminal
  log stream model
  terminal viewport abstraction
  optional PTY adapter

crates/desktop_testing
  fixtures
  fake services
  screenshot scenarios
  contract and visual tests
```

Codex may adjust crate granularity after measuring compile time, but it must preserve the boundaries.

## 4. Core contracts

The exact GPUI signatures may differ. Preserve these semantic contracts.

```rust
pub struct WidgetId(pub &'static str);
pub struct WidgetInstanceId(pub String);

pub enum DockRegion {
    Left,
    Center,
    Right,
    Bottom,
    Floating,
}

pub struct WidgetDescriptor {
    pub id: WidgetId,
    pub title: &'static str,
    pub default_region: DockRegion,
    pub min_size: Size,
    pub preferred_size: Size,
    pub singleton: bool,
    pub capabilities: &'static [WidgetCapability],
}

pub trait WidgetFactory: Send + Sync {
    fn descriptor(&self) -> &WidgetDescriptor;
    fn create(
        &self,
        instance: WidgetInstanceId,
        services: WidgetServices,
        persisted: Option<serde_json::Value>,
    ) -> Box<dyn WorkbenchWidget>;
}

pub trait WorkbenchWidget {
    fn id(&self) -> &WidgetInstanceId;
    fn title(&self) -> WidgetTitle;
    fn render(&mut self, ui: &mut WidgetUiContext);
    fn handle_action(&mut self, action: &DesktopAction);
    fn save_state(&self) -> serde_json::Value;
    fn commands(&self) -> Vec<CommandDescriptor>;
}
```

Do not force every widget to share mutable global state. Widgets subscribe to selected read models and dispatch actions.

## 5. Widget services

A widget receives interfaces, not concrete clients.

```rust
pub struct WidgetServices {
    pub actions: Arc<dyn ActionDispatcher>,
    pub selectors: Arc<dyn ReadModelSelectors>,
    pub commands: Arc<CommandRegistry>,
    pub theme: Arc<ThemeService>,
    pub icons: Arc<IconRegistry>,
    pub artifacts: Arc<ArtifactRendererRegistry>,
}
```

Widgets do not receive:

- `reqwest::Client`;
- database handles;
- Tokio runtime handles;
- raw filesystem roots;
- Git repositories;
- model-provider clients;
- Podman/Docker handles.

## 6. State model

Use a store composed of slices:

```text
ConnectionState
WorkspaceState
RunState
TaskState
AgentState
TranscriptState
ApprovalState
ModelCatalogState
ToolCatalogState
KnowledgeBaseState
ScheduleState
ConfigurationState
LayoutState
TerminalState
NotificationState
```

Each slice exposes stable read models.

Concrete backend payloads are translated into desktop domain types before widgets see them.

## 7. Action model

Examples:

```rust
enum DesktopAction {
    SelectWorkspace(WorkspaceId),
    SelectRun(RunId),
    SendMessage(SendMessageRequest),
    DecideApproval(ApprovalDecision),
    ToggleTool { workspace: WorkspaceId, tool: ToolId, enabled: bool },
    AttachKnowledgeBase(KnowledgeBaseId),
    CreateAgent(AgentDraft),
    UpdateAgent(AgentDefinition),
    CreateSchedule(ScheduleDraft),
    OpenFile(WorkspacePath),
    RequestGitStatus(WorkspaceId),
    SetLayoutPreset(LayoutPresetId),
    ResizePane(PaneId, f32),
    OpenArtifact(ArtifactId),
}
```

Actions describe intent. Effect handlers perform external work.

## 8. Registry model

The composition root registers:

- widget factories;
- configuration pages;
- transcript message renderers;
- artifact renderers;
- commands;
- icons;
- layout presets.

Registration is compile-time in v1.

Example:

```rust
registry.widgets.register(TaskListWidgetFactory::new());
registry.widgets.register(AgentTopologyWidgetFactory::new());
registry.config_pages.register(ToolsConfigPageFactory::new());
registry.message_renderers.register(ToolResultRenderer::new());
registry.artifact_renderers.register(HtmlArtifactRenderer::new());
registry.layouts.register(DefaultWorkbenchLayout::descriptor());
```

The shell must not contain a `match` over every known widget type.

## 9. Configuration page plugin contract

```rust
pub trait ConfigPageFactory: Send + Sync {
    fn id(&self) -> ConfigPageId;
    fn label(&self) -> &'static str;
    fn icon(&self) -> IconId;
    fn order(&self) -> i32;
    fn create(&self, services: ConfigPageServices) -> Box<dyn ConfigPage>;
}
```

The initial pages are:

- Tools
- KB
- Agent
- Cron
- Conf

Adding a page must require registration only.

## 10. Transcript renderer contract

```rust
pub trait MessageRenderer: Send + Sync {
    fn priority(&self) -> i32;
    fn supports(&self, content: &MessageContent) -> bool;
    fn render(
        &self,
        content: &MessageContent,
        context: &MessageRenderContext,
    ) -> RenderedMessageContent;
}
```

Initial renderers:

- plain text;
- Markdown;
- code block;
- image/media;
- file attachment;
- tool request/result;
- approval;
- plan/task update;
- agent/team event;
- HTML artifact;
- unknown/fallback.

Unknown event/content types must remain visible through a safe fallback renderer.

## 11. Artifact renderer contract

```rust
pub trait ArtifactRenderer: Send + Sync {
    fn id(&self) -> ArtifactRendererId;
    fn supports(&self, media_type: &str, metadata: &ArtifactMetadata) -> bool;
    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview;
    fn open(&self, artifact: &ArtifactRef, host: &dyn ArtifactHost) -> Result<()>;
}
```

The message card asks the registry for a renderer. It does not know about WebKit, images, PDFs, or external programs.

## 12. Layout serialization

Use a versioned representation such as RON or JSON.

The schema must support:

```text
Split(horizontal|vertical, ratio, children)
Tabs(active, children)
Stack(children)
Widget(widget_id, instance_id, state)
Collapsed(widget_id)
```

On incompatible layout versions:

- preserve the old file;
- migrate if possible;
- otherwise load the default preset and show a non-destructive warning.

## 13. Extension policy

V1 extension mechanisms:

- compile-time Rust registration;
- backend-provided model/tool/agent/KB/schedule data;
- MCP and API extensions through the existing harness;
- external artifact viewers;
- future local extension process over a versioned IPC protocol.

Do not use Rust `cdylib` plugins in v1. Rust ABI and GPUI instability make them the wrong initial boundary.

## 14. Modularity acceptance tests

The test suite must prove:

1. a fake Task List can replace the production Task List through registration;
2. a sixth configuration page can be added without editing the notebook implementation;
3. a custom transcript renderer can be registered in a test;
4. a layout file can move the terminal to another region;
5. widget tests run with fake services and no backend;
6. domain/API crates compile without GPUI;
7. no concrete widget imports another concrete widget;
8. the shell composes only descriptors, factories, and layout nodes.
