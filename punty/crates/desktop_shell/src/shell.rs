use std::collections::BTreeMap;

use desktop_components::{
    BadgeTone, ButtonVariant, CrossAxisAlignment, MainAxisAlignment, UiActionId, UiEvent, UiId,
    UiInsets, UiLength, UiNode, UiNodeKind, UiRole, UiStyle,
};
use desktop_state::{DesktopAction, DesktopReadModel};
use desktop_theme::{
    BorderToken, ColorToken, ControlSize, RadiusToken, SpaceToken, TextStyleToken,
};
use thiserror::Error;

use crate::{
    LayoutDocument, LayoutNode, WidgetId, WidgetInstanceId, WidgetRegistry, WorkbenchWidget,
};

pub struct WorkbenchShell {
    layout: LayoutDocument,
    widgets: BTreeMap<WidgetInstanceId, Box<dyn WorkbenchWidget>>,
    active_section: PrimarySection,
    inspector_tab: InspectorTab,
    drawer_tab: DrawerTab,
    drawer_open: bool,
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
enum PrimarySection {
    #[default]
    Workbench,
    Runs,
    Tasks,
    Agents,
    Files,
    Context,
    Models,
    Tools,
    Artifacts,
    Automations,
    Observability,
    Settings,
}

impl PrimarySection {
    const ALL: [Self; 12] = [
        Self::Workbench,
        Self::Runs,
        Self::Tasks,
        Self::Agents,
        Self::Files,
        Self::Context,
        Self::Models,
        Self::Tools,
        Self::Artifacts,
        Self::Automations,
        Self::Observability,
        Self::Settings,
    ];

    const fn id(self) -> &'static str {
        match self {
            Self::Workbench => "workbench",
            Self::Runs => "runs",
            Self::Tasks => "tasks",
            Self::Agents => "agents",
            Self::Files => "files",
            Self::Context => "context",
            Self::Models => "models",
            Self::Tools => "tools",
            Self::Artifacts => "artifacts",
            Self::Automations => "automations",
            Self::Observability => "observability",
            Self::Settings => "settings",
        }
    }

    const fn label(self) -> &'static str {
        match self {
            Self::Workbench => "Workbench",
            Self::Runs => "Runs",
            Self::Tasks => "Tasks",
            Self::Agents => "Agents",
            Self::Files => "Files",
            Self::Context => "Context & memory",
            Self::Models => "Models",
            Self::Tools => "Tools & MCP",
            Self::Artifacts => "Artifacts",
            Self::Automations => "Automations",
            Self::Observability => "Observability",
            Self::Settings => "Settings",
        }
    }

    const fn short_label(self) -> &'static str {
        match self {
            Self::Workbench => "W",
            Self::Runs => "R",
            Self::Tasks => "T",
            Self::Agents => "A",
            Self::Files => "F",
            Self::Context => "C",
            Self::Models => "M",
            Self::Tools => "X",
            Self::Artifacts => "O",
            Self::Automations => "S",
            Self::Observability => "V",
            Self::Settings => "⚙",
        }
    }

    fn parse(value: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|section| section.id() == value)
    }

    const fn config_page(self) -> Option<&'static str> {
        match self {
            Self::Agents => Some("agents"),
            Self::Context => Some("kb"),
            Self::Models => Some("models"),
            Self::Tools => Some("tools"),
            Self::Artifacts => Some("artifacts"),
            Self::Automations => Some("cron"),
            Self::Observability => Some("observability"),
            Self::Settings => Some("conf"),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
enum DrawerTab {
    #[default]
    Terminal,
    Tasks,
    Problems,
    Events,
    GitDiff,
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
enum InspectorTab {
    #[default]
    Run,
    Agents,
    Context,
    Approval,
}

impl InspectorTab {
    const ALL: [Self; 4] = [Self::Run, Self::Agents, Self::Context, Self::Approval];

    const fn id(self) -> &'static str {
        match self {
            Self::Run => "run",
            Self::Agents => "agents",
            Self::Context => "context",
            Self::Approval => "approval",
        }
    }

    const fn label(self) -> &'static str {
        match self {
            Self::Run => "Run",
            Self::Agents => "Agents",
            Self::Context => "Context",
            Self::Approval => "Approval",
        }
    }

    fn parse(value: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|tab| tab.id() == value)
    }
}

impl DrawerTab {
    const ALL: [Self; 5] = [
        Self::Terminal,
        Self::Tasks,
        Self::Problems,
        Self::Events,
        Self::GitDiff,
    ];

    const fn id(self) -> &'static str {
        match self {
            Self::Terminal => "terminal",
            Self::Tasks => "tasks",
            Self::Problems => "problems",
            Self::Events => "events",
            Self::GitDiff => "git-diff",
        }
    }

    const fn label(self) -> &'static str {
        match self {
            Self::Terminal => "Terminal",
            Self::Tasks => "Tasks",
            Self::Problems => "Problems",
            Self::Events => "Events",
            Self::GitDiff => "Git Diff",
        }
    }

    fn parse(value: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|tab| tab.id() == value)
    }
}

impl WorkbenchShell {
    pub fn instantiate(
        layout: LayoutDocument,
        registry: &WidgetRegistry,
    ) -> Result<Self, ShellError> {
        layout.validate()?;
        let mut widgets = BTreeMap::new();
        instantiate_node(&layout.root, registry, &mut widgets)?;
        Ok(Self {
            layout,
            widgets,
            active_section: PrimarySection::Workbench,
            inspector_tab: InspectorTab::Run,
            drawer_tab: DrawerTab::Terminal,
            drawer_open: true,
        })
    }

    pub fn layout(&self) -> &LayoutDocument {
        &self.layout
    }

    pub fn replace_layout(
        &mut self,
        layout: LayoutDocument,
        registry: &WidgetRegistry,
    ) -> Result<(), ShellError> {
        let replacement = Self::instantiate(layout, registry)?;
        *self = replacement;
        Ok(())
    }

    pub fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        let rail = render_icon_rail(self.active_section);
        let top_bar = render_top_bar(state, self.active_section);
        let content = self.render_active_section(state);
        let status_bar = render_status_bar(state);

        let mut main = UiNode::column(vec![top_bar, content, status_bar]);
        main.style.width = UiLength::Fill;
        main.style.height = UiLength::Fill;
        main.style.grow = 1;
        main.style.gap = SpaceToken::None;
        main.style.min_width = Some(0);
        main.style.min_height = Some(0);

        let mut root = UiNode::row(vec![rail, main]);
        root.style.background = Some(ColorToken::AppBackground);
        root.style.border = Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::AccentRed,
        });
        root.style.padding = UiInsets::all(SpaceToken::None);
        root.style.gap = SpaceToken::None;
        root.style.width = UiLength::Fill;
        root.style.height = UiLength::Fill;
        root.style.min_width = Some(0);
        root.style.min_height = Some(0);
        root.semantics.role = UiRole::Application;
        root.semantics.label = Some("Punty desktop".to_owned());
        root.with_id("punty.shell")
    }

    pub fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let action = event_action(event)?.as_str();
        if let Some(section) = action.strip_prefix("shell.section:") {
            let section = PrimarySection::parse(section)?;
            self.active_section = section;
            return section
                .config_page()
                .map(|page_id| DesktopAction::SwitchConfigPage {
                    page_id: page_id.into(),
                });
        }
        if let Some(tab) = action.strip_prefix("shell.drawer:") {
            self.drawer_tab = DrawerTab::parse(tab)?;
            self.drawer_open = true;
            return None;
        }
        if let Some(tab) = action.strip_prefix("shell.inspector:") {
            self.inspector_tab = InspectorTab::parse(tab)?;
            return None;
        }
        if action == "shell.drawer.toggle" {
            self.drawer_open = !self.drawer_open;
            return None;
        }
        if let Some(instance) = action.strip_prefix("shell.tab:") {
            activate_tab(&mut self.layout.root, instance);
            return None;
        }
        let (_, instance) = action.split_once("::")?;
        self.widgets
            .get_mut(&WidgetInstanceId(instance.to_owned()))
            .and_then(|widget| widget.handle_event(event))
    }

    pub fn widget_count(&self) -> usize {
        self.widgets.len()
    }

    fn render_active_section(&mut self, state: &DesktopReadModel) -> UiNode {
        let mut content = match self.active_section {
            PrimarySection::Workbench if self.layout.id == "default-workbench" => {
                self.render_product_workbench(state)
            }
            PrimarySection::Workbench => {
                render_layout_node(&self.layout.root, &mut self.widgets, state, "root")
            }
            section => self.render_dedicated_section(section, state),
        };
        content.style.width = UiLength::Fill;
        content.style.height = UiLength::Fill;
        content.style.grow = 1;
        content.style.min_width = Some(0);
        content.style.min_height = Some(0);
        content
    }

    fn render_product_workbench(&mut self, state: &DesktopReadModel) -> UiNode {
        let browser = self.render_widget("conversations-main", state);

        let mut transcript = self.render_widget("transcript-main", state);
        transcript.style.height = UiLength::Fill;
        transcript.style.grow = 1;
        transcript.style.min_height = Some(220);
        let mut inference = self.render_widget("inference-main", state);
        inference.style.height = UiLength::Auto;
        inference.style.grow = 0;
        let mut composer = self.render_widget("composer-main", state);
        composer.style.height = UiLength::Px(148);
        composer.style.grow = 0;
        composer.style.min_height = Some(112);
        let mut center = UiNode::column(vec![transcript, inference, composer]);
        center.style.width = UiLength::Fill;
        center.style.height = UiLength::Fill;
        center.style.grow = 76;
        center.style.min_width = Some(0);
        center.style.min_height = Some(0);

        let inspector = self.render_inspector(state);
        let upper = split_row(vec![(76, center), (24, inspector)]);

        let mut work_area_children = vec![upper];
        if self.drawer_open {
            work_area_children.push(self.render_drawer(state));
        } else {
            work_area_children.push(render_collapsed_drawer());
        }
        let mut work_area = UiNode::column(work_area_children);
        work_area.style.width = UiLength::Fill;
        work_area.style.height = UiLength::Fill;
        work_area.style.grow = 82;
        work_area.style.gap = SpaceToken::None;
        work_area.style.min_width = Some(0);
        work_area.style.min_height = Some(0);

        split_row(vec![(18, browser), (82, work_area)])
            .with_id("screen.workbench")
            .with_role(UiRole::Region)
            .with_accessible_label("Workbench")
    }

    fn render_inspector(&mut self, state: &DesktopReadModel) -> UiNode {
        let tabs = InspectorTab::ALL
            .into_iter()
            .map(|tab| {
                shell_tab_button(
                    format!("inspector.tab.{}", tab.id()),
                    tab.label(),
                    format!("shell.inspector:{}", tab.id()),
                    tab == self.inspector_tab,
                )
            })
            .collect();
        let body = match self.inspector_tab {
            InspectorTab::Run => {
                let mut column = UiNode::column(vec![
                    self.render_widget("activity-main", state),
                    self.render_widget("usage-main", state),
                    run_facts(state),
                ]);
                column.style.width = UiLength::Fill;
                column.style.height = UiLength::Fill;
                column.style.grow = 1;
                column.style.min_height = Some(0);
                column
            }
            InspectorTab::Agents => {
                let mut column = UiNode::column(vec![
                    self.render_widget("agents-main", state),
                    self.render_widget("topology-main", state),
                ]);
                column.style.width = UiLength::Fill;
                column.style.height = UiLength::Fill;
                column.style.grow = 1;
                column.style.min_height = Some(0);
                column
            }
            InspectorTab::Context => context_inspector(state),
            InspectorTab::Approval => approval_inspector(state),
        };
        let mut inspector = UiNode::column(vec![UiNode::row(tabs), body]);
        inspector.style.background = Some(ColorToken::Surface);
        inspector.style.border = Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::Border,
        });
        inspector.style.width = UiLength::Fill;
        inspector.style.height = UiLength::Fill;
        inspector.style.gap = SpaceToken::None;
        inspector.style.min_width = Some(0);
        inspector.style.min_height = Some(0);
        inspector.with_id("workbench.inspector")
    }

    fn render_drawer(&mut self, state: &DesktopReadModel) -> UiNode {
        let tabs = DrawerTab::ALL
            .into_iter()
            .map(|tab| {
                shell_tab_button(
                    format!("drawer.tab.{}", tab.id()),
                    tab.label(),
                    format!("shell.drawer:{}", tab.id()),
                    tab == self.drawer_tab,
                )
            })
            .chain(std::iter::once(shell_ghost_button(
                "drawer.toggle",
                "Collapse",
                "shell.drawer.toggle",
            )))
            .collect();
        let body = match self.drawer_tab {
            DrawerTab::Terminal => self.render_widget("terminal-main", state),
            DrawerTab::Tasks => self.render_widget("tasks-main", state),
            DrawerTab::Problems => problems_view(state),
            DrawerTab::Events => event_summary(state),
            DrawerTab::GitDiff => git_diff_view(state),
        };
        let mut drawer = UiNode::column(vec![UiNode::row(tabs), body]);
        drawer.style.background = Some(ColorToken::Panel);
        drawer.style.foreground = Some(ColorToken::TextPrimaryLight);
        drawer.style.border = Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::Border,
        });
        drawer.style.width = UiLength::Fill;
        drawer.style.height = UiLength::Percent(28);
        drawer.style.min_height = Some(190);
        drawer.style.gap = SpaceToken::None;
        drawer.with_id("workbench.drawer")
    }

    fn render_dedicated_section(
        &mut self,
        section: PrimarySection,
        state: &DesktopReadModel,
    ) -> UiNode {
        let body = match section {
            PrimarySection::Runs => split_row(vec![
                (30, self.render_widget("conversations-main", state)),
                (70, self.render_center_stack(state, true)),
            ]),
            PrimarySection::Tasks => split_row(vec![
                (38, self.render_widget("tasks-main", state)),
                (62, self.render_center_stack(state, false)),
            ]),
            PrimarySection::Agents => split_row(vec![
                (35, self.render_widget("agents-main", state)),
                (65, self.render_widget("topology-main", state)),
            ]),
            PrimarySection::Files => split_row(vec![
                (46, self.render_widget("workspace-main", state)),
                (54, self.render_widget("resource-main", state)),
            ]),
            PrimarySection::Context => split_row(vec![
                (30, self.render_widget("usage-main", state)),
                (70, self.render_widget("config-main", state)),
            ]),
            PrimarySection::Models => split_row(vec![
                (28, self.render_widget("usage-main", state)),
                (72, self.render_widget("config-main", state)),
            ]),
            PrimarySection::Tools | PrimarySection::Automations | PrimarySection::Settings => {
                self.render_widget("config-main", state)
            }
            PrimarySection::Artifacts => split_row(vec![
                (60, self.render_widget("config-main", state)),
                (40, self.render_widget("resource-main", state)),
            ]),
            PrimarySection::Observability => split_row(vec![
                (28, self.render_widget("usage-main", state)),
                (72, self.render_widget("config-main", state)),
            ]),
            PrimarySection::Workbench => unreachable!("handled by render_active_section"),
        };

        let mut screen = UiNode::column(vec![section_heading(section, state), body]);
        screen.style.width = UiLength::Fill;
        screen.style.height = UiLength::Fill;
        screen.style.grow = 1;
        screen.style.gap = SpaceToken::None;
        screen.style.min_width = Some(0);
        screen.style.min_height = Some(0);
        screen.with_id(format!("screen.{}", section.id()))
    }

    fn render_center_stack(&mut self, state: &DesktopReadModel, include_composer: bool) -> UiNode {
        let mut transcript = self.render_widget("transcript-main", state);
        transcript.style.height = UiLength::Fill;
        transcript.style.grow = 1;
        transcript.style.min_height = Some(220);
        let mut children = vec![transcript];
        if include_composer {
            let mut inference = self.render_widget("inference-main", state);
            inference.style.height = UiLength::Auto;
            inference.style.grow = 0;
            let mut composer = self.render_widget("composer-main", state);
            composer.style.height = UiLength::Px(148);
            composer.style.grow = 0;
            composer.style.min_height = Some(112);
            children.push(inference);
            children.push(composer);
        }
        let mut center = UiNode::column(children);
        center.style.width = UiLength::Fill;
        center.style.height = UiLength::Fill;
        center.style.grow = 1;
        center.style.min_width = Some(0);
        center.style.min_height = Some(0);
        center
    }

    fn render_widget(&mut self, instance: &str, state: &DesktopReadModel) -> UiNode {
        self.widgets
            .get_mut(&WidgetInstanceId(instance.to_owned()))
            .map(|widget| prefix_widget_actions(widget.render(state), instance))
            .unwrap_or_else(|| missing_node(instance))
    }
}

fn render_icon_rail(active: PrimarySection) -> UiNode {
    let mut children = vec![
        UiNode::text("AH")
            .with_id("rail.brand")
            .with_accessible_label("Punty"),
        UiNode::new(UiNodeKind::Divider).with_id("rail.divider.primary"),
    ];
    children.extend(PrimarySection::ALL.into_iter().map(|section| {
        let mut button = UiNode::button(
            format!("rail.{}", section.id()),
            section.short_label(),
            format!("shell.section:{}", section.id()),
        );
        if let UiNodeKind::Button { variant, size, .. } = &mut button.kind {
            *variant = if section == active {
                ButtonVariant::Primary
            } else {
                ButtonVariant::Ghost
            };
            *size = ControlSize::Regular;
        }
        button.style.width = UiLength::Px(42);
        button.style.min_width = Some(42);
        button.semantics.label = Some(section.label().to_owned());
        button.semantics.description = Some(format!(
            "Open {} · Alt+{}",
            section.label(),
            PrimarySection::ALL
                .iter()
                .position(|candidate| *candidate == section)
                .map_or(0, |index| index + 1)
        ));
        button.semantics.selected = Some(section == active);
        button
    }));
    let mut rail = UiNode::column(children);
    rail.style = UiStyle {
        background: Some(ColorToken::Frame),
        foreground: Some(ColorToken::TextPrimaryLight),
        border: Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::FrameHighlight,
        }),
        padding: UiInsets::symmetric(SpaceToken::Sm, SpaceToken::Sm),
        gap: SpaceToken::Xs,
        width: UiLength::Px(64),
        height: UiLength::Fill,
        min_width: Some(64),
        min_height: Some(0),
        cross_axis_alignment: CrossAxisAlignment::Center,
        ..UiStyle::default()
    };
    rail.semantics.role = UiRole::Region;
    rail.semantics.label = Some("Primary navigation".to_owned());
    rail.with_id("shell.navigation")
}

fn render_top_bar(state: &DesktopReadModel, section: PrimarySection) -> UiNode {
    let workspace = state.selected_workspace();
    let run = state.selected_run();
    let workspace_name = workspace.map_or("No workspace", |workspace| workspace.name.as_str());
    let workspace_detail = workspace.map_or("Select or create a workspace", |workspace| {
        workspace.root_path.as_str()
    });
    let run_title = run.map_or("No run selected", |run| run.title.as_str());
    let run_state = run.map_or("idle", |run| run.state.as_str());
    let model = run.map_or("automatic routing", |run| {
        run.model_selection
            .as_deref()
            .unwrap_or(run.model_profile.as_str())
    });
    let spent = run.map_or_else(
        || "$0.00".to_owned(),
        |run| format!("${:.2} / ${:.2}", run.spent_usd, run.budget_usd),
    );
    let context = state
        .selected_agent()
        .and_then(|agent| {
            state
                .contexts
                .values()
                .filter(|manifest| manifest.agent_instance_id == agent.id)
                .max_by_key(|manifest| manifest.created_at.as_str())
        })
        .map_or_else(
            || "context —".to_owned(),
            |manifest| {
                format!(
                    "context {}%",
                    manifest
                        .total_estimated_tokens
                        .saturating_mul(100)
                        .checked_div(manifest.max_input_tokens)
                        .unwrap_or(0)
                        .min(100)
                )
            },
        );
    let connection = connection_label(&state.connection);

    let mut workspace_block = UiNode::column(vec![
        UiNode::text(workspace_name).with_id("topbar.workspace.name"),
        UiNode::text(workspace_detail).with_id("topbar.workspace.detail"),
    ]);
    workspace_block.style.width = UiLength::Percent(24);
    workspace_block.style.min_width = Some(220);

    let mut run_block = UiNode::column(vec![
        UiNode::row(vec![
            UiNode::text(section.label()).with_id("topbar.section"),
            UiNode::text("/").with_id("topbar.crumb.separator"),
            UiNode::text(run_title).with_id("topbar.run.title"),
        ]),
        UiNode::text(run.map_or_else(|| "Run —".to_owned(), |run| format!("Run {}", run.id)))
            .with_id("topbar.run.id"),
    ]);
    run_block.style.width = UiLength::Fill;
    run_block.style.grow = 1;
    run_block.style.min_width = Some(0);

    let status = UiNode::row(vec![
        UiNode::badge(run_state, tone_for_state(run_state)),
        UiNode::badge(model, BadgeTone::Neutral),
        UiNode::badge(context, BadgeTone::Info),
        UiNode::badge(spent, BadgeTone::Neutral),
        UiNode::badge(connection, tone_for_state(connection)),
    ]);

    let mut top = UiNode::row(vec![workspace_block, run_block, status]);
    top.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        padding: UiInsets::symmetric(SpaceToken::Sm, SpaceToken::Lg),
        gap: SpaceToken::Lg,
        width: UiLength::Fill,
        height: UiLength::Px(52),
        min_width: Some(0),
        min_height: Some(52),
        cross_axis_alignment: CrossAxisAlignment::Center,
        ..UiStyle::default()
    };
    top.semantics.role = UiRole::Region;
    top.semantics.label = Some("System status".to_owned());
    top.with_id("shell.topbar")
}

fn render_status_bar(state: &DesktopReadModel) -> UiNode {
    let pending = state.pending_actions.len();
    let approvals = state.pending_approvals_for_selected_run().len();
    let events = state.transcript_for_selected_run().len();
    let connection = connection_label(&state.connection);
    let mut status = UiNode::row(vec![
        UiNode::badge(connection, tone_for_state(connection)),
        UiNode::text(format!("{pending} operations")),
        UiNode::text(format!("{approvals} approvals")),
        UiNode::text(format!("{events} canonical events")),
        UiNode::text("Ctrl+J drawer · Alt+1…9 sections"),
    ]);
    status.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextMuted),
        border: Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        padding: UiInsets::symmetric(SpaceToken::Xs, SpaceToken::Lg),
        gap: SpaceToken::Lg,
        width: UiLength::Fill,
        height: UiLength::Px(30),
        min_width: Some(0),
        min_height: Some(30),
        cross_axis_alignment: CrossAxisAlignment::Center,
        text_style: Some(TextStyleToken::Metadata),
        ..UiStyle::default()
    };
    status.semantics.role = UiRole::Status;
    status.semantics.label = Some("Application status".to_owned());
    status.with_id("shell.statusbar")
}

fn split_row(children: Vec<(u8, UiNode)>) -> UiNode {
    let children = children
        .into_iter()
        .map(|(grow, mut child)| {
            child.style.grow = grow;
            child.style.height = UiLength::Fill;
            child.style.min_width = Some(0);
            child.style.min_height = Some(0);
            child
        })
        .collect();
    let mut row = UiNode::row(children);
    row.style.width = UiLength::Fill;
    row.style.height = UiLength::Fill;
    row.style.grow = 1;
    row.style.gap = SpaceToken::None;
    row.style.min_width = Some(0);
    row.style.min_height = Some(0);
    row
}

fn shell_tab_button(
    id: impl Into<UiId>,
    label: impl Into<String>,
    action: impl Into<UiActionId>,
    selected: bool,
) -> UiNode {
    let mut button = UiNode::button(id, label, action);
    if let UiNodeKind::Button { variant, size, .. } = &mut button.kind {
        *variant = if selected {
            ButtonVariant::Primary
        } else {
            ButtonVariant::Ghost
        };
        *size = ControlSize::Compact;
    }
    button.semantics.selected = Some(selected);
    button
}

fn shell_ghost_button(
    id: impl Into<UiId>,
    label: impl Into<String>,
    action: impl Into<UiActionId>,
) -> UiNode {
    let mut button = UiNode::button(id, label, action);
    if let UiNodeKind::Button { variant, size, .. } = &mut button.kind {
        *variant = ButtonVariant::Ghost;
        *size = ControlSize::Compact;
    }
    button
}

fn section_heading(section: PrimarySection, state: &DesktopReadModel) -> UiNode {
    let summary = match section {
        PrimarySection::Runs => format!(
            "{} runs in the current workspace",
            state.runs_for_selected_workspace().len()
        ),
        PrimarySection::Tasks => format!(
            "{} tasks in the current run",
            state.tasks_for_selected_run().len()
        ),
        PrimarySection::Agents => format!(
            "{} live agents · {} definitions",
            state.agents_for_selected_run().len(),
            state.agent_definitions.len()
        ),
        PrimarySection::Files => format!(
            "{} indexed paths",
            state.files_for_selected_workspace().len()
        ),
        PrimarySection::Context => format!(
            "{} manifests · {} knowledge bases",
            state.contexts.len(),
            state.knowledge_bases.len()
        ),
        PrimarySection::Models => format!(
            "{} routes · {} providers",
            state.models.len(),
            state.model_providers.len()
        ),
        PrimarySection::Tools => format!("{} registered tools", state.tools.len()),
        PrimarySection::Artifacts => format!("{} artifacts", state.artifacts.len()),
        PrimarySection::Automations => format!("{} schedules", state.schedules.len()),
        PrimarySection::Observability => format!(
            "{} executions · revision {}",
            state.executions.len(),
            state.revision
        ),
        PrimarySection::Settings => "Local desktop preferences and server capabilities".to_owned(),
        PrimarySection::Workbench => "Canonical operator workbench".to_owned(),
    };
    let mut heading = UiNode::row(vec![
        UiNode::text(section.label()).with_id(format!("screen.{}.title", section.id())),
        UiNode::text(summary).with_id(format!("screen.{}.summary", section.id())),
    ]);
    heading.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        padding: UiInsets::symmetric(SpaceToken::Sm, SpaceToken::Lg),
        gap: SpaceToken::Lg,
        width: UiLength::Fill,
        min_width: Some(0),
        main_axis_alignment: MainAxisAlignment::SpaceBetween,
        cross_axis_alignment: CrossAxisAlignment::Center,
        text_style: Some(TextStyleToken::PanelHeading),
        ..UiStyle::default()
    };
    heading
}

fn run_facts(state: &DesktopReadModel) -> UiNode {
    let Some(run) = state.selected_run() else {
        return empty_state(
            "inspector.run.empty",
            "No run selected",
            "Open a conversation to inspect its authoritative state, budget, and policy.",
        );
    };
    UiNode::panel(
        "inspector.run.facts",
        "Run facts",
        Some(run.id.to_string()),
        vec![
            fact_row("State", run.state.as_str()),
            fact_row("Root agent", &run.root_agent),
            fact_row("Model profile", &run.model_profile),
            fact_row(
                "Concrete model",
                run.model_selection.as_deref().unwrap_or("policy routed"),
            ),
            fact_row("Version", &run.version.to_string()),
            fact_row("Updated", &run.updated_at),
        ],
    )
}

fn context_inspector(state: &DesktopReadModel) -> UiNode {
    let manifest = state.selected_agent().and_then(|agent| {
        state
            .contexts
            .values()
            .filter(|manifest| manifest.agent_instance_id == agent.id)
            .max_by_key(|manifest| manifest.created_at.as_str())
    });
    let Some(manifest) = manifest else {
        return empty_state(
            "inspector.context.empty",
            "No context manifest",
            "The exact source-linked manifest appears after the first model request.",
        );
    };
    let mut source_rows: Vec<_> = manifest
        .sources
        .iter()
        .take(20)
        .enumerate()
        .map(|(index, source)| {
            UiNode::text(format!("{} · {}", index + 1, source.source_type))
                .with_id(format!("inspector.context.source.{index}"))
        })
        .collect();
    if source_rows.is_empty() {
        source_rows.push(UiNode::text("No included sources"));
    }
    UiNode::panel(
        "inspector.context.manifest",
        "Context manifest",
        Some(manifest.context_id.to_string()),
        vec![
            fact_row("Profile", &manifest.model_profile),
            fact_row(
                "Estimated tokens",
                &format!(
                    "{} / {}",
                    manifest.total_estimated_tokens, manifest.max_input_tokens
                ),
            ),
            fact_row(
                "Reserved output",
                &manifest.reserved_output_tokens.to_string(),
            ),
            UiNode::list(
                "inspector.context.sources",
                "Included context sources",
                source_rows,
            ),
        ],
    )
}

fn approval_inspector(state: &DesktopReadModel) -> UiNode {
    let approvals = state.pending_approvals_for_selected_run();
    if approvals.is_empty() {
        return empty_state(
            "inspector.approval.empty",
            "No pending approvals",
            "Governed side effects and their exact scope appear here before execution.",
        );
    }
    let rows = approvals
        .into_iter()
        .map(|approval| {
            UiNode::panel(
                format!("inspector.approval.{}", approval.id),
                approval.title.clone(),
                Some(format!("{} · {}", approval.kind, approval.state)),
                vec![
                    fact_row("Summary", &approval.summary),
                    fact_row("Created", &approval.created_at),
                    fact_row("Scope", "Choose explicitly before approval"),
                    UiNode::text(
                        "Use the canonical approval card to choose scope, edit, approve, or deny.",
                    ),
                ],
            )
        })
        .collect();
    UiNode::list("inspector.approval.list", "Pending approval requests", rows)
}

fn problems_view(state: &DesktopReadModel) -> UiNode {
    let mut rows = Vec::new();
    for pending in state.pending_actions.values() {
        if let desktop_state::PendingState::Failed { reason } = &pending.state {
            rows.push(UiNode::panel(
                format!("problem.action.{}", pending.id),
                "Operation failed",
                Some(pending.id.to_string()),
                vec![UiNode::text(reason.clone()).with_role(UiRole::Alert)],
            ));
        }
    }
    match &state.connection {
        desktop_state::ConnectionState::Failed { reason }
        | desktop_state::ConnectionState::Stale { reason, .. } => rows.push(UiNode::panel(
            "problem.connection",
            "Connection problem",
            None,
            vec![UiNode::text(reason.clone()).with_role(UiRole::Alert)],
        )),
        _ => {}
    }
    if rows.is_empty() {
        empty_state(
            "drawer.problems.empty",
            "No active problems",
            "Transport, command, permission, and reconciliation failures are collected here.",
        )
    } else {
        UiNode::list("drawer.problems.list", "Active problems", rows)
    }
}

fn event_summary(state: &DesktopReadModel) -> UiNode {
    let rows = state
        .transcript_for_selected_run()
        .iter()
        .rev()
        .take(50)
        .map(|entry| {
            UiNode::row(vec![
                UiNode::text(entry.event.sequence.to_string()),
                UiNode::badge(entry.event.event_kind.as_str(), BadgeTone::Neutral),
                UiNode::text(entry.event.occurred_at.clone()),
            ])
            .with_id(format!("drawer.event.{}", entry.event.event_id))
        })
        .collect::<Vec<_>>();
    if rows.is_empty() {
        empty_state(
            "drawer.events.empty",
            "No canonical events",
            "Events appear here in descending sequence order after a run is opened.",
        )
    } else {
        UiNode::list("drawer.events.list", "Canonical event summary", rows)
    }
}

fn git_diff_view(state: &DesktopReadModel) -> UiNode {
    let Some(diff) = state.git_diff_for_selected_workspace() else {
        return empty_state(
            "drawer.git.empty",
            "No Git diff loaded",
            "Open Files and refresh Git status to load a backend-governed bounded diff.",
        );
    };
    UiNode::panel(
        "drawer.git.diff",
        "Git diff",
        Some(format!("{} bytes", diff.diff.len())),
        vec![UiNode::text(diff.diff.clone()).with_style(UiStyle {
            text_style: Some(TextStyleToken::Code),
            ..UiStyle::default()
        })],
    )
}

fn render_collapsed_drawer() -> UiNode {
    let mut row = UiNode::row(vec![
        UiNode::text("Work drawer"),
        shell_ghost_button("drawer.expand", "Open", "shell.drawer.toggle"),
    ]);
    row.style = UiStyle {
        background: Some(ColorToken::Panel),
        foreground: Some(ColorToken::TextPrimaryLight),
        border: Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::Border,
        }),
        padding: UiInsets::symmetric(SpaceToken::Xs, SpaceToken::Lg),
        gap: SpaceToken::Sm,
        width: UiLength::Fill,
        height: UiLength::Px(32),
        min_width: Some(0),
        min_height: Some(32),
        main_axis_alignment: MainAxisAlignment::SpaceBetween,
        cross_axis_alignment: CrossAxisAlignment::Center,
        ..UiStyle::default()
    };
    row.with_id("workbench.drawer.collapsed")
}

fn empty_state(id: &str, title: &str, detail: &str) -> UiNode {
    let mut state = UiNode::column(vec![
        UiNode::text(title).with_style(UiStyle {
            text_style: Some(TextStyleToken::BodyStrong),
            ..UiStyle::default()
        }),
        UiNode::text(detail),
    ]);
    state.style = UiStyle {
        background: Some(ColorToken::SurfaceRaised),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(desktop_components::UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        radius: RadiusToken::Subtle,
        padding: UiInsets::all(SpaceToken::Lg),
        gap: SpaceToken::Sm,
        width: UiLength::Fill,
        min_width: Some(0),
        ..UiStyle::default()
    };
    state.with_id(id).with_role(UiRole::Status)
}

fn fact_row(label: &str, value: &str) -> UiNode {
    let mut row = UiNode::row(vec![UiNode::text(label), UiNode::text(value)]);
    row.style.main_axis_alignment = MainAxisAlignment::SpaceBetween;
    row.style.padding = UiInsets::symmetric(SpaceToken::Xs, SpaceToken::None);
    row.style.gap = SpaceToken::Sm;
    row.style.text_style = Some(TextStyleToken::Metadata);
    row
}

fn connection_label(connection: &desktop_state::ConnectionState) -> &'static str {
    match connection {
        desktop_state::ConnectionState::Offline => "offline",
        desktop_state::ConnectionState::Connecting => "connecting",
        desktop_state::ConnectionState::Connected { .. } => "connected",
        desktop_state::ConnectionState::Reconnecting { .. } => "reconnecting",
        desktop_state::ConnectionState::Stale { .. } => "stale",
        desktop_state::ConnectionState::Failed { .. } => "failed",
    }
}

fn tone_for_state(state: &str) -> BadgeTone {
    match state {
        "connected" | "completed" | "healthy" | "approved" => BadgeTone::Success,
        "running" | "streaming" | "connecting" | "reconnecting" => BadgeTone::Info,
        "waiting" | "pending" | "stale" | "interrupted" => BadgeTone::Warning,
        "offline" | "failed" | "cancelled" | "denied" | "expired" => BadgeTone::Danger,
        _ => BadgeTone::Neutral,
    }
}

fn instantiate_node(
    node: &LayoutNode,
    registry: &WidgetRegistry,
    widgets: &mut BTreeMap<WidgetInstanceId, Box<dyn WorkbenchWidget>>,
) -> Result<(), ShellError> {
    match node {
        LayoutNode::Widget {
            id,
            instance,
            state,
            ..
        } => {
            let widget_id = WidgetId(id.clone());
            let factory = registry
                .get(&widget_id)
                .ok_or_else(|| ShellError::MissingWidget(id.clone()))?;
            let instance_id = WidgetInstanceId(instance.clone());
            widgets.insert(
                instance_id.clone(),
                factory.create(instance_id, state.clone()),
            );
        }
        LayoutNode::Split { children, .. }
        | LayoutNode::Tabs { children, .. }
        | LayoutNode::Stack { children } => {
            for child in children {
                instantiate_node(child, registry, widgets)?;
            }
        }
    }
    Ok(())
}

fn render_layout_node(
    node: &LayoutNode,
    widgets: &mut BTreeMap<WidgetInstanceId, Box<dyn WorkbenchWidget>>,
    state: &DesktopReadModel,
    path: &str,
) -> UiNode {
    match node {
        LayoutNode::Split {
            axis,
            ratios,
            children,
        } => {
            let children = children
                .iter()
                .zip(ratios)
                .enumerate()
                .map(|(index, (child, ratio))| {
                    let mut rendered =
                        render_layout_node(child, widgets, state, &format!("{path}.split.{index}"));
                    rendered.style.grow = ratio_to_grow(*ratio);
                    match axis {
                        crate::SplitAxis::Horizontal => {
                            rendered.style.height = UiLength::Fill;
                            rendered.style.min_width = Some(0);
                        }
                        crate::SplitAxis::Vertical => {
                            rendered.style.width = UiLength::Fill;
                            rendered.style.min_height = Some(0);
                        }
                    }
                    rendered
                })
                .collect();
            let mut split = match axis {
                crate::SplitAxis::Horizontal => UiNode::row(children),
                crate::SplitAxis::Vertical => UiNode::column(children),
            };
            split.style.gap = SpaceToken::Sm;
            split.style.width = UiLength::Fill;
            split.style.height = UiLength::Fill;
            split.style.min_width = Some(0);
            split.style.min_height = Some(0);
            split.with_id(UiId::new(format!("layout.{path}.split.{axis:?}")))
        }
        LayoutNode::Tabs { active, children } => {
            let tabs = children
                .iter()
                .filter_map(|child| {
                    let (id, instance) = primary_widget(child)?;
                    let selected = instance == active;
                    let mut button = UiNode::button(
                        format!("shell.tab.button.{instance}"),
                        title_case(id),
                        format!("shell.tab:{instance}"),
                    );
                    button.semantics.selected = Some(selected);
                    if let UiNodeKind::Button { variant, .. } = &mut button.kind {
                        *variant = if selected {
                            ButtonVariant::Primary
                        } else {
                            ButtonVariant::Secondary
                        };
                    }
                    Some(button)
                })
                .collect();
            let selected = children.iter().find(|child| {
                child
                    .widget_instances()
                    .iter()
                    .any(|instance| instance == active)
            });
            let mut body = selected
                .map(|child| render_layout_node(child, widgets, state, &format!("{path}.active")))
                .unwrap_or_else(|| missing_node("missing-active-tab"));
            body.style.grow = 1;
            body.style.height = UiLength::Fill;
            body.style.min_height = Some(0);
            let mut tabs = UiNode::column(vec![UiNode::row(tabs), body]);
            tabs.style.gap = SpaceToken::Xs;
            tabs.style.width = UiLength::Fill;
            tabs.style.height = UiLength::Fill;
            tabs.style.min_width = Some(0);
            tabs.style.min_height = Some(0);
            tabs.with_id(format!("layout.{path}.tabs"))
        }
        LayoutNode::Stack { children } => UiNode::column(
            children
                .iter()
                .enumerate()
                .map(|(index, child)| {
                    render_layout_node(child, widgets, state, &format!("{path}.stack.{index}"))
                })
                .collect(),
        )
        .with_id(format!("layout.{path}.stack")),
        LayoutNode::Widget {
            id,
            instance,
            collapsed,
            ..
        } => {
            if *collapsed {
                return UiNode::text(format!("{id} · collapsed"))
                    .with_id(UiId::new(format!("collapsed-{instance}")));
            }
            widgets
                .get_mut(&WidgetInstanceId(instance.clone()))
                .map(|widget| prefix_widget_actions(widget.render(state), instance))
                .unwrap_or_else(|| missing_node(instance))
        }
    }
}

fn ratio_to_grow(ratio: f32) -> u8 {
    (ratio * 100.0).round().clamp(1.0, 100.0) as u8
}

fn primary_widget(node: &LayoutNode) -> Option<(&str, &str)> {
    match node {
        LayoutNode::Widget { id, instance, .. } => Some((id, instance)),
        LayoutNode::Split { children, .. }
        | LayoutNode::Tabs { children, .. }
        | LayoutNode::Stack { children } => children.iter().find_map(primary_widget),
    }
}

fn title_case(value: &str) -> String {
    value
        .split(['-', '_'])
        .map(|part| {
            let mut chars = part.chars();
            chars.next().map_or_else(String::new, |first| {
                first.to_uppercase().collect::<String>() + chars.as_str()
            })
        })
        .collect::<Vec<_>>()
        .join(" ")
}

fn activate_tab(node: &mut LayoutNode, instance: &str) -> bool {
    match node {
        LayoutNode::Tabs { active, children } => {
            if children.iter().any(|child| {
                child
                    .widget_instances()
                    .iter()
                    .any(|value| value == instance)
            }) {
                *active = instance.to_owned();
                return true;
            }
            children
                .iter_mut()
                .any(|child| activate_tab(child, instance))
        }
        LayoutNode::Split { children, .. } | LayoutNode::Stack { children } => children
            .iter_mut()
            .any(|child| activate_tab(child, instance)),
        LayoutNode::Widget { .. } => false,
    }
}

fn prefix_widget_actions(mut node: UiNode, instance: &str) -> UiNode {
    match &mut node.kind {
        UiNodeKind::Button { action, .. } | UiNodeKind::Select { action, .. } => {
            *action = prefixed(action, instance);
        }
        UiNodeKind::TextInput {
            action,
            submit_action,
            ..
        } => {
            *action = prefixed(action, instance);
            if let Some(submit) = submit_action {
                *submit = prefixed(submit, instance);
            }
        }
        UiNodeKind::Row { children }
        | UiNodeKind::Column { children }
        | UiNodeKind::List { items: children } => {
            for child in children {
                *child = prefix_widget_actions(child.clone(), instance);
            }
        }
        UiNodeKind::Panel {
            header_actions,
            children,
            ..
        } => {
            for child in header_actions.iter_mut().chain(children.iter_mut()) {
                *child = prefix_widget_actions(child.clone(), instance);
            }
        }
        UiNodeKind::Scroll { child, .. } => {
            **child = prefix_widget_actions((**child).clone(), instance);
        }
        UiNodeKind::Text { .. }
        | UiNodeKind::Badge { .. }
        | UiNodeKind::Icon { .. }
        | UiNodeKind::Spacer
        | UiNodeKind::Divider => {}
    }
    node
}

fn prefixed(action: &UiActionId, instance: &str) -> UiActionId {
    UiActionId::new(format!("{}::{instance}", action.as_str()))
}

fn event_action(event: &UiEvent) -> Option<&UiActionId> {
    match event {
        UiEvent::Activated { action, .. }
        | UiEvent::ValueChanged { action, .. }
        | UiEvent::Submitted { action, .. }
        | UiEvent::SelectionChanged { action, .. } => Some(action),
        UiEvent::FocusChanged { .. } => None,
    }
}

fn missing_node(id: &str) -> UiNode {
    UiNode::text(format!("Widget unavailable: {id}")).with_id(UiId::new(format!("missing-{id}")))
}

#[derive(Debug, Error)]
pub enum ShellError {
    #[error(transparent)]
    Layout(#[from] crate::LayoutError),
    #[error("layout references unregistered widget {0}")]
    MissingWidget(String),
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use desktop_components::{UiEvent, UiId, UiNode};
    use desktop_state::{DesktopAction, DesktopReadModel};
    use serde_json::Value;

    use super::*;
    use crate::{
        DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory,
        WidgetInstanceId,
    };

    struct LabelFactory {
        descriptor: WidgetDescriptor,
        label: &'static str,
    }

    struct LabelWidget {
        instance: WidgetInstanceId,
        label: &'static str,
    }

    impl WorkbenchWidget for LabelWidget {
        fn instance_id(&self) -> &WidgetInstanceId {
            &self.instance
        }

        fn render(&mut self, _state: &DesktopReadModel) -> UiNode {
            UiNode::text(self.label).with_id(UiId::new(self.instance.0.clone()))
        }

        fn handle_event(&mut self, _event: &UiEvent) -> Option<DesktopAction> {
            None
        }

        fn save_state(&self) -> Value {
            Value::Null
        }

        fn commands(&self) -> Vec<crate::CommandDescriptor> {
            Vec::new()
        }
    }

    impl WidgetFactory for LabelFactory {
        fn descriptor(&self) -> &WidgetDescriptor {
            &self.descriptor
        }

        fn create(
            &self,
            instance: WidgetInstanceId,
            _persisted: Option<Value>,
        ) -> Box<dyn WorkbenchWidget> {
            Box::new(LabelWidget {
                instance,
                label: self.label,
            })
        }
    }

    fn factory(label: &'static str) -> Arc<dyn WidgetFactory> {
        Arc::new(LabelFactory {
            descriptor: WidgetDescriptor {
                id: WidgetId::from("tasks"),
                title: "Tasks",
                icon: "tasks",
                default_region: DockRegion::Left,
                min_size: LogicalSize {
                    width: 100.0,
                    height: 100.0,
                },
                preferred_size: LogicalSize {
                    width: 240.0,
                    height: 300.0,
                },
                singleton: false,
                capabilities: &[WidgetCapability::Selection],
            },
            label,
        })
    }

    fn layout() -> LayoutDocument {
        LayoutDocument {
            version: 1,
            id: "substitution".to_owned(),
            root: LayoutNode::Widget {
                id: "tasks".to_owned(),
                instance: "tasks-main".to_owned(),
                collapsed: false,
                state: None,
            },
        }
    }

    fn contains_id(node: &UiNode, expected: &str) -> bool {
        if node.id.as_ref().is_some_and(|id| id.as_str() == expected) {
            return true;
        }
        match &node.kind {
            UiNodeKind::Row { children }
            | UiNodeKind::Column { children }
            | UiNodeKind::List { items: children } => {
                children.iter().any(|child| contains_id(child, expected))
            }
            UiNodeKind::Panel {
                header_actions,
                children,
                ..
            } => header_actions
                .iter()
                .chain(children)
                .any(|child| contains_id(child, expected)),
            UiNodeKind::Scroll { child, .. } => contains_id(child, expected),
            UiNodeKind::Text { .. }
            | UiNodeKind::Badge { .. }
            | UiNodeKind::Button { .. }
            | UiNodeKind::Select { .. }
            | UiNodeKind::TextInput { .. }
            | UiNodeKind::Icon { .. }
            | UiNodeKind::Spacer
            | UiNodeKind::Divider => false,
        }
    }

    #[test]
    fn widget_implementation_can_be_substituted_without_shell_change() {
        let mut first = WidgetRegistry::default();
        first
            .register(factory("implementation A"))
            .expect("register");
        let mut second = WidgetRegistry::default();
        second
            .register(factory("implementation B"))
            .expect("register");

        let state = DesktopReadModel::default();
        let mut a = WorkbenchShell::instantiate(layout(), &first).expect("shell A");
        let mut b = WorkbenchShell::instantiate(layout(), &second).expect("shell B");
        assert_ne!(a.render(&state), b.render(&state));
    }

    #[test]
    fn product_shell_exposes_every_primary_destination() {
        let mut registry = WidgetRegistry::default();
        registry
            .register(factory("implementation"))
            .expect("register");
        let mut shell = WorkbenchShell::instantiate(layout(), &registry).expect("shell");
        let tree = shell.render(&DesktopReadModel::default());

        assert!(contains_id(&tree, "punty.shell"));
        assert!(contains_id(&tree, "shell.topbar"));
        assert!(contains_id(&tree, "shell.statusbar"));
        for section in PrimarySection::ALL {
            assert!(
                contains_id(&tree, &format!("rail.{}", section.id())),
                "missing {} destination",
                section.label()
            );
        }
        tree.validate().expect("product shell is a valid UI tree");
    }

    #[test]
    fn shell_navigation_is_local_and_configuration_destinations_dispatch_page_selection() {
        let mut registry = WidgetRegistry::default();
        registry
            .register(factory("implementation"))
            .expect("register");
        let mut shell = WorkbenchShell::instantiate(layout(), &registry).expect("shell");

        let no_action = shell.handle_event(&UiEvent::Activated {
            source: UiId::from("rail.runs"),
            action: UiActionId::from("shell.section:runs"),
        });
        assert_eq!(no_action, None);
        assert!(contains_id(
            &shell.render(&DesktopReadModel::default()),
            "screen.runs"
        ));

        let action = shell.handle_event(&UiEvent::Activated {
            source: UiId::from("rail.settings"),
            action: UiActionId::from("shell.section:settings"),
        });
        assert_eq!(
            action,
            Some(DesktopAction::SwitchConfigPage {
                page_id: "conf".into()
            })
        );
        assert!(contains_id(
            &shell.render(&DesktopReadModel::default()),
            "screen.settings"
        ));
    }
}
