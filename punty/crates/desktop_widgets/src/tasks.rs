use std::collections::BTreeSet;
use std::sync::Arc;

use desktop_api::{AgentInstanceId, CreateTask, TaskId, TaskState, UpdateTask};
use desktop_components::{
    BadgeTone, ScrollAxis, SelectOption, UiBorder, UiFlexBasis, UiInsets, UiLength, UiNode,
    UiNodeKind, UiStyle,
};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{DesktopAction, DesktopReadModel, ResourceClass, ResourceState};
use desktop_theme::{BorderToken, ColorToken, RadiusToken, SpaceToken};

use crate::common::{TypedWidgetFactory, WidgetBehavior, empty_or_list, event_parts, state_tone};

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<TaskList>::new(WidgetDescriptor {
        id: WidgetId::from("tasks"),
        title: "Task list",
        icon: desktop_theme::icon_ids::CHECK,
        default_region: DockRegion::Left,
        min_size: LogicalSize {
            width: 220.0,
            height: 170.0,
        },
        preferred_size: LogicalSize {
            width: 340.0,
            height: 310.0,
        },
        singleton: false,
        capabilities: &[
            WidgetCapability::Selection,
            WidgetCapability::Commands,
            WidgetCapability::Search,
            WidgetCapability::Resize,
        ],
    }))
}

#[derive(Default)]
struct TaskList {
    selected_run: Option<desktop_api::RunId>,
    filter: TaskFilter,
    create_open: bool,
    create_title: String,
    create_description: String,
    create_assignee: String,
    expanded_tasks: BTreeSet<TaskId>,
}

#[derive(Clone, Copy, Default)]
enum TaskFilter {
    #[default]
    Open,
    All,
    Completed,
}

impl TaskFilter {
    fn accepts(self, state: &str) -> bool {
        match self {
            Self::All => true,
            Self::Completed => state == "completed",
            Self::Open => !matches!(state, "completed" | "failed" | "cancelled"),
        }
    }

    fn value(self) -> &'static str {
        match self {
            Self::Open => "open",
            Self::All => "all",
            Self::Completed => "completed",
        }
    }
}

impl WidgetBehavior for TaskList {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.selected_run = state.selected_run_id.clone();
        let mut tasks: Vec<_> = state
            .tasks
            .values()
            .filter(|task| {
                state.selected_run_id.as_ref() == Some(&task.run_id)
                    && self.filter.accepts(task.state.as_str())
            })
            .collect();
        tasks.sort_by_key(|task| task.ordinal);

        let rows = tasks
            .into_iter()
            .map(|task| {
                let expanded = self.expanded_tasks.contains(&task.id);
                let mut controls = Vec::new();
                if !matches!(task.state.as_str(), "completed" | "failed" | "cancelled") {
                    controls.push(UiNode::button(
                        format!("task.complete.{}", task.id),
                        "Done",
                        format!("task.complete:{}", task.id),
                    ));
                }
                if matches!(
                    task.state.as_str(),
                    "queued" | "completed" | "failed" | "cancelled"
                ) && task.assignee_agent_instance_id.is_none()
                {
                    controls.push(UiNode::button(
                        format!("task.remove.{}", task.id),
                        "Remove",
                        format!("task.remove:{}", task.id),
                    ));
                }
                if task.description.chars().count() > 120 {
                    controls.push(UiNode::button(
                        format!("task.toggle.{}", task.id),
                        if expanded {
                            "Less detail"
                        } else {
                            "More detail"
                        },
                        format!("task.toggle:{}", task.id),
                    ));
                }
                let assignee = task
                    .assignee_agent_instance_id
                    .as_ref()
                    .and_then(|id| state.agents.get(id))
                    .map_or_else(
                        || {
                            task.assignee_agent_instance_id
                                .as_ref()
                                .map_or_else(|| "Unassigned".to_owned(), ToString::to_string)
                        },
                        |agent| agent.title.clone(),
                    );
                task_card(
                    format!("task.row.{}", task.id),
                    vec![
                        UiNode::row(vec![
                            UiNode::text(format!("#{:02} {}", task.ordinal, task.title)),
                            UiNode::badge(task.state.as_str(), state_tone(task.state.as_str())),
                        ]),
                        UiNode::text(format!("Assignee · {assignee}")),
                        UiNode::text(if expanded {
                            task.description.clone()
                        } else {
                            compact_text(&task.description, 120)
                        }),
                        UiNode::row(controls),
                    ],
                )
            })
            .collect();

        let filter = UiNode::select(
            "tasks.filter",
            "Task filter",
            self.filter.value(),
            vec![
                desktop_components::SelectOption::new("open", "Open"),
                desktop_components::SelectOption::new("all", "All"),
                desktop_components::SelectOption::new("completed", "Completed"),
            ],
            "tasks.filter",
        );
        let add = command_button(
            "tasks.add",
            "New task",
            "tasks.add",
            state.selected_run_id.is_none() || self.create_open,
        );
        let editor = self.create_open.then(|| {
            let mut assignee_options = vec![SelectOption::new("__none__", "Unassigned")];
            assignee_options.extend(
                state
                    .agents
                    .values()
                    .filter(|agent| Some(&agent.run_id) == state.selected_run_id.as_ref())
                    .map(|agent| SelectOption::new(agent.id.to_string(), agent.title.clone())),
            );
            task_form_card(vec![
                UiNode::row(vec![
                    UiNode::badge("NEW TASK", BadgeTone::Info),
                    UiNode::text("Persisted by the Python control plane"),
                ]),
                UiNode::text_input(
                    "tasks.create.title",
                    "Title",
                    &self.create_title,
                    "Implement deployment gate",
                    "tasks.create.title",
                ),
                UiNode::text_input(
                    "tasks.create.description",
                    "Description",
                    &self.create_description,
                    "Outcome and acceptance evidence",
                    "tasks.create.description",
                ),
                UiNode::select(
                    "tasks.create.assignee",
                    "Assignee",
                    &self.create_assignee,
                    assignee_options,
                    "tasks.create.assignee",
                ),
                UiNode::row(vec![
                    command_button(
                        "tasks.create.submit",
                        "Create queued task",
                        "tasks.create.submit",
                        self.selected_run.is_none()
                            || self.create_title.trim().is_empty()
                            || self.create_description.trim().is_empty(),
                    ),
                    UiNode::button("tasks.create.cancel", "Cancel", "tasks.create.cancel"),
                ]),
            ])
        });
        let mut children = vec![UiNode::row(vec![filter, add])];
        if let Some(editor) = editor {
            children.push(editor);
        }
        if let Some(notice) = task_resource_notice(state) {
            children.push(notice);
        }
        children.push(intrinsic_list(empty_or_list(
            "tasks.list",
            "Run tasks",
            "No tasks in this view",
            rows,
        )));
        let body = UiNode::column(children).with_id("tasks.body");
        UiNode::panel(
            "widget.tasks",
            "Tasks",
            Some(format!(
                "{} total · backend-authoritative",
                state
                    .tasks
                    .values()
                    .filter(|task| state.selected_run_id.as_ref() == Some(&task.run_id))
                    .count()
            )),
            vec![UiNode::scroll_manual(ScrollAxis::Vertical, body)],
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        if action == "tasks.filter" {
            self.filter = match value? {
                "all" => TaskFilter::All,
                "completed" => TaskFilter::Completed,
                _ => TaskFilter::Open,
            };
            return None;
        }
        if action == "tasks.add" {
            self.selected_run.as_ref()?;
            self.create_open = true;
            self.create_title.clear();
            self.create_description.clear();
            self.create_assignee = "__none__".to_owned();
            return None;
        }
        if action == "tasks.create.title" {
            self.create_title = value.unwrap_or_default().to_owned();
            return None;
        }
        if action == "tasks.create.description" {
            self.create_description = value.unwrap_or_default().to_owned();
            return None;
        }
        if action == "tasks.create.assignee" {
            self.create_assignee = value.unwrap_or("__none__").to_owned();
            return None;
        }
        if action == "tasks.create.cancel" {
            self.reset_create_form();
            return None;
        }
        if action == "tasks.create.submit" {
            let run_id = self.selected_run.clone()?;
            let title = self.create_title.trim().to_owned();
            let description = self.create_description.trim().to_owned();
            if title.is_empty() || description.is_empty() {
                return None;
            }
            let assignee_agent_instance_id = (self.create_assignee != "__none__"
                && !self.create_assignee.trim().is_empty())
            .then(|| AgentInstanceId::new(self.create_assignee.trim()));
            self.reset_create_form();
            return Some(DesktopAction::CreateTask {
                run_id,
                request: CreateTask {
                    title,
                    description,
                    state: TaskState::new("queued"),
                    assignee_agent_instance_id,
                },
            });
        }
        if let Some(id) = action.strip_prefix("task.toggle:") {
            let id = TaskId::new(id);
            if !self.expanded_tasks.remove(&id) {
                self.expanded_tasks.insert(id);
            }
            return None;
        }
        if let Some(id) = action.strip_prefix("task.complete:") {
            return Some(DesktopAction::UpdateTask {
                task_id: TaskId::new(id),
                request: UpdateTask {
                    state: Some(TaskState::new("completed")),
                    ..UpdateTask::default()
                },
            });
        }
        action
            .strip_prefix("task.remove:")
            .map(|id| DesktopAction::DeleteTask {
                task_id: TaskId::new(id),
            })
    }
}

impl TaskList {
    fn reset_create_form(&mut self) {
        self.create_open = false;
        self.create_title.clear();
        self.create_description.clear();
        self.create_assignee.clear();
    }
}

fn task_resource_notice(state: &DesktopReadModel) -> Option<UiNode> {
    if state.selected_run_id.is_none() {
        return Some(task_notice(
            "tasks.no-run",
            "NO RUN SELECTED",
            "Select a run to inspect or create authoritative tasks.",
            BadgeTone::Neutral,
        ));
    }
    match state.resource_state(ResourceClass::Tasks) {
        Some(ResourceState::Loading) => Some(task_notice(
            "tasks.loading",
            "LOADING TASKS",
            "Fetching the task projection for the selected run.",
            BadgeTone::Info,
        )),
        Some(ResourceState::Unavailable { reason }) => Some(task_notice(
            "tasks.unavailable",
            "TASKS UNAVAILABLE",
            reason,
            BadgeTone::Warning,
        )),
        Some(ResourceState::Failed { reason }) => Some(task_notice(
            "tasks.failed",
            "TASK LOAD FAILED",
            reason,
            BadgeTone::Danger,
        )),
        Some(ResourceState::Stale { reason }) => Some(task_notice(
            "tasks.stale",
            "TASK VIEW STALE",
            reason,
            BadgeTone::Warning,
        )),
        Some(ResourceState::Ready) | None => None,
    }
}

fn task_notice(id: &str, label: &str, detail: &str, tone: BadgeTone) -> UiNode {
    task_card(
        id.to_owned(),
        vec![UiNode::badge(label, tone), UiNode::text(detail.to_owned())],
    )
}

fn task_form_card(children: Vec<UiNode>) -> UiNode {
    let mut card = task_card("tasks.create".to_owned(), children);
    if let Some(border) = card.style.border.as_mut() {
        border.color = ColorToken::AccentBlue;
    }
    card.semantics.label = Some("Create task".to_owned());
    card
}

fn task_card(id: String, children: Vec<UiNode>) -> UiNode {
    let mut card = UiNode::column(children).with_id(id);
    card.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        radius: RadiusToken::Subtle,
        padding: UiInsets::all(SpaceToken::Sm),
        gap: SpaceToken::Xs,
        width: UiLength::Fill,
        min_width: Some(0),
        ..UiStyle::default()
    };
    card.semantics.label = Some("Task".to_owned());
    card
}

fn compact_text(value: &str, max_chars: usize) -> String {
    let mut characters = value.chars();
    let visible = characters.by_ref().take(max_chars).collect::<String>();
    if characters.next().is_some() {
        format!("{}…", visible.trim_end())
    } else {
        visible
    }
}

fn intrinsic_list(mut node: UiNode) -> UiNode {
    node.style.flex_basis = UiFlexBasis::Auto;
    node.style.grow = 0;
    node.style.shrink = Some(0);
    node
}

fn command_button(id: &str, label: &str, action: &str, disabled: bool) -> UiNode {
    let mut button = UiNode::button(id, label, action);
    if let UiNodeKind::Button {
        disabled: current, ..
    } = &mut button.kind
    {
        *current = disabled;
    }
    button.semantics.disabled = disabled;
    button
}

#[cfg(test)]
mod tests {
    use desktop_components::{UiActionId, UiEvent, UiId};

    use super::*;

    fn changed(instance: &WidgetInstanceId, action: &str, value: &str) -> UiEvent {
        UiEvent::ValueChanged {
            source: UiId::from(action),
            action: UiActionId::new(format!("{action}::{}", instance.0)),
            value: value.to_owned(),
        }
    }

    fn activated(instance: &WidgetInstanceId, action: &str) -> UiEvent {
        UiEvent::Activated {
            source: UiId::from(action),
            action: UiActionId::new(format!("{action}::{}", instance.0)),
        }
    }

    fn visit(node: &UiNode, callback: &mut impl FnMut(&UiNode)) {
        callback(node);
        match &node.kind {
            UiNodeKind::Row { children } | UiNodeKind::Column { children } => {
                for child in children {
                    visit(child, callback);
                }
            }
            UiNodeKind::Panel {
                header_actions,
                children,
                ..
            } => {
                for child in header_actions.iter().chain(children) {
                    visit(child, callback);
                }
            }
            UiNodeKind::List { items } => {
                for child in items {
                    visit(child, callback);
                }
            }
            UiNodeKind::Scroll { child, .. } => visit(child, callback),
            _ => {}
        }
    }

    fn has_id(tree: &UiNode, id: &str) -> bool {
        let mut found = false;
        visit(tree, &mut |node| {
            found |= node.id.as_ref().is_some_and(|value| value.0 == id);
        });
        found
    }

    #[test]
    fn task_form_emits_operator_content_and_assignment() {
        let instance = WidgetInstanceId::from("task-test");
        let run_id = desktop_api::RunId::new("run_1");
        let mut widget = TaskList {
            selected_run: Some(run_id.clone()),
            ..TaskList::default()
        };

        assert!(
            widget
                .handle_event(&instance, &activated(&instance, "tasks.add"))
                .is_none()
        );
        assert!(widget.create_open);
        for (action, value) in [
            ("tasks.create.title", "Ship it"),
            ("tasks.create.description", "Pass every release gate"),
            ("tasks.create.assignee", "agent_1"),
        ] {
            assert!(
                widget
                    .handle_event(&instance, &changed(&instance, action, value))
                    .is_none()
            );
        }

        let action = widget
            .handle_event(&instance, &activated(&instance, "tasks.create.submit"))
            .expect("create action");
        assert_eq!(
            action,
            DesktopAction::CreateTask {
                run_id,
                request: CreateTask {
                    title: "Ship it".to_owned(),
                    description: "Pass every release gate".to_owned(),
                    state: TaskState::new("queued"),
                    assignee_agent_instance_id: Some(AgentInstanceId::new("agent_1")),
                },
            }
        );
        assert!(!widget.create_open);
    }

    #[test]
    fn task_form_rejects_blank_content() {
        let instance = WidgetInstanceId::from("task-test");
        let mut widget = TaskList {
            selected_run: Some(desktop_api::RunId::new("run_1")),
            create_open: true,
            create_title: "  ".to_owned(),
            create_description: "Evidence".to_owned(),
            ..TaskList::default()
        };
        assert!(
            widget
                .handle_event(&instance, &activated(&instance, "tasks.create.submit"))
                .is_none()
        );
        assert!(widget.create_open);
    }

    #[test]
    fn task_panel_uses_one_scroll_owner_and_exposes_no_run_state() {
        let tree = TaskList::default().render(
            &WidgetInstanceId::from("task-test"),
            &DesktopReadModel::default(),
        );
        let mut scrolls = 0;
        visit(&tree, &mut |node| {
            scrolls += usize::from(matches!(node.kind, UiNodeKind::Scroll { .. }));
        });
        assert_eq!(scrolls, 1);
        assert!(has_id(&tree, "tasks.no-run"));
    }

    #[test]
    fn task_detail_toggle_and_unicode_compaction_are_deterministic() {
        let instance = WidgetInstanceId::from("task-test");
        let mut widget = TaskList::default();
        widget.handle_event(&instance, &activated(&instance, "task.toggle:task-1"));
        assert!(widget.expanded_tasks.contains(&TaskId::new("task-1")));
        widget.handle_event(&instance, &activated(&instance, "task.toggle:task-1"));
        assert!(!widget.expanded_tasks.contains(&TaskId::new("task-1")));
        assert_eq!(compact_text("αβγδε", 3), "αβγ…");
        assert_eq!(compact_text("short", 20), "short");
    }
}
