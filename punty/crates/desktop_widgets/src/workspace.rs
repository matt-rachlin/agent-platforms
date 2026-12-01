use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

use desktop_api::{
    AgentDefinitionId, CreateRun, CreateWorkspace, RunId, WorkspaceGitDiffQuery, WorkspaceId,
};
use desktop_components::{BadgeTone, ScrollAxis, SelectOption, UiNode, UiNodeKind};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{DesktopAction, DesktopReadModel};

use crate::common::{TypedWidgetFactory, WidgetBehavior, empty_or_list, event_parts, state_tone};

pub(crate) fn browser_factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<WorkspaceBrowser>::new(descriptor(
        "workspace-browser",
        "Workspace files",
        desktop_theme::icon_ids::FOLDER,
    )))
}

pub(crate) fn conversations_factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<ConversationBrowser>::new(descriptor(
        "workspace-conversations",
        "Workspace conversations",
        desktop_theme::icon_ids::COMMAND,
    )))
}

fn descriptor(id: &str, title: &'static str, icon: &'static str) -> WidgetDescriptor {
    WidgetDescriptor {
        id: WidgetId::from(id),
        title,
        icon,
        default_region: DockRegion::Right,
        min_size: LogicalSize {
            width: 250.0,
            height: 180.0,
        },
        preferred_size: LogicalSize {
            width: 390.0,
            height: 320.0,
        },
        singleton: false,
        capabilities: &[
            WidgetCapability::Selection,
            WidgetCapability::Search,
            WidgetCapability::Commands,
            WidgetCapability::Resize,
        ],
    }
}

struct WorkspaceBrowser {
    workspace_id: Option<WorkspaceId>,
    show_create: bool,
    create_name: String,
    create_root_path: String,
    query: String,
}

impl Default for WorkspaceBrowser {
    fn default() -> Self {
        Self {
            workspace_id: None,
            show_create: false,
            create_name: "New workspace".to_owned(),
            create_root_path: String::new(),
            query: String::new(),
        }
    }
}

impl WidgetBehavior for WorkspaceBrowser {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.workspace_id = state.selected_workspace_id.clone();
        let mut workspaces: Vec<_> = state
            .workspaces
            .values()
            .filter(|workspace| workspace.state.as_str() == "active")
            .collect();
        workspaces.sort_by_key(|workspace| workspace.name.to_lowercase());
        let mut workspace_options: Vec<_> = workspaces
            .iter()
            .map(|workspace| SelectOption::new(workspace.id.to_string(), workspace.name.clone()))
            .collect();
        let workspace_value = self
            .workspace_id
            .as_ref()
            .map(ToString::to_string)
            .unwrap_or_else(|| "__none__".to_owned());
        workspace_options.insert(
            0,
            SelectOption::new(
                "__none__",
                if workspaces.is_empty() {
                    "No active workspaces"
                } else {
                    "Select a workspace"
                },
            ),
        );
        let mut selector = UiNode::select(
            "workspace.selector",
            "Active workspace",
            workspace_value,
            workspace_options,
            "workspace.select",
        );
        if workspaces.is_empty() {
            if let UiNodeKind::Select { disabled, .. } = &mut selector.kind {
                *disabled = true;
            }
            selector.semantics.disabled = true;
        }
        let git_status = state.git_status_for_selected_workspace();
        let git_by_path: BTreeMap<_, _> = git_status
            .into_iter()
            .flat_map(|status| status.entries.iter())
            .map(|entry| (entry.path.as_str(), entry))
            .collect();
        let files = state
            .files_for_selected_workspace()
            .iter()
            .filter(|entry| {
                self.query.trim().is_empty()
                    || entry
                        .path
                        .to_lowercase()
                        .contains(&self.query.trim().to_lowercase())
            })
            .take(300)
            .map(|entry| {
                let is_directory = entry.kind == "directory";
                let mut row = vec![
                    UiNode::icon(
                        if is_directory {
                            desktop_theme::icon_ids::FOLDER
                        } else {
                            desktop_theme::icon_ids::FILE
                        },
                        if is_directory { "Folder" } else { "File" },
                        16,
                    ),
                    UiNode::text(entry.path.clone()),
                    UiNode::badge(
                        if is_directory {
                            "DIR".to_owned()
                        } else {
                            format!("{} B", entry.size_bytes)
                        },
                        BadgeTone::Neutral,
                    ),
                ];
                if !is_directory {
                    if let Some(change) = git_by_path.get(entry.path.as_str()) {
                        row.push(UiNode::badge(
                            format!("{}{}", change.index_status, change.worktree_status),
                            BadgeTone::Warning,
                        ));
                    }
                    row.push(UiNode::button(
                        format!("file.open.{}", encode_action_value(&entry.path)),
                        "Open",
                        format!("file.open:{}", encode_action_value(&entry.path)),
                    ));
                }
                UiNode::row(row).with_id(format!("file.row.{}", stable_path_id(&entry.path)))
            })
            .collect();
        let create_pending = state.pending_actions.values().any(|pending| {
            matches!(&pending.action, DesktopAction::CreateWorkspace { .. })
                && operation_active(&pending.state)
        });
        let mut children = vec![
            UiNode::row(vec![
                selector,
                UiNode::button(
                    "workspace.create.toggle",
                    if self.show_create { "Close" } else { "New" },
                    "workspace.create.toggle",
                ),
            ]),
            UiNode::text_input(
                "workspace.files.search",
                "Filter files",
                &self.query,
                "Search paths",
                "workspace.files.search",
            ),
        ];
        if self.show_create {
            children.push(UiNode::panel(
                "workspace.create",
                "Create workspace",
                Some("Leave the root path empty for backend-managed storage".to_owned()),
                vec![
                    UiNode::text_input(
                        "workspace.create.name",
                        "Name",
                        &self.create_name,
                        "Project workspace",
                        "workspace.create.name",
                    ),
                    UiNode::text_input(
                        "workspace.create.root",
                        "Existing root path (optional)",
                        &self.create_root_path,
                        "/path/already/available/to-the-backend",
                        "workspace.create.root",
                    ),
                    command_button(
                        "workspace.create.submit",
                        if create_pending {
                            "Creating…"
                        } else {
                            "Create and select"
                        },
                        "workspace.create.submit",
                        self.create_name.trim().is_empty() || create_pending,
                    ),
                ],
            ));
        }
        children.extend([
            UiNode::row(vec![UiNode::badge(
                "BACKEND-GOVERNED FILES",
                BadgeTone::Info,
            )]),
            UiNode::scroll(
                ScrollAxis::Vertical,
                empty_or_list(
                    "workspace.files",
                    "Workspace files",
                    if self.query.trim().is_empty() {
                        "No files loaded for this workspace"
                    } else {
                        "No files match this filter"
                    },
                    files,
                ),
            ),
            git_projection(state),
        ]);
        UiNode::panel(
            "widget.workspace",
            "Workspace & files",
            state
                .selected_workspace()
                .map(|workspace| format!("{} · backend-managed", workspace.root_path)),
            children,
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        if action == "workspace.create.toggle" {
            self.show_create = !self.show_create;
            return None;
        }
        if action == "workspace.files.search" {
            self.query = value.unwrap_or_default().to_owned();
            return None;
        }
        if action == "workspace.create.name" {
            self.create_name = value.unwrap_or_default().to_owned();
            return None;
        }
        if action == "workspace.create.root" {
            self.create_root_path = value.unwrap_or_default().to_owned();
            return None;
        }
        if action == "workspace.create.submit" {
            let name = self.create_name.trim().to_owned();
            if name.is_empty() {
                return None;
            }
            let root_path = non_empty(&self.create_root_path);
            self.show_create = false;
            return Some(DesktopAction::CreateWorkspace {
                request: CreateWorkspace { name, root_path },
            });
        }
        if action == "workspace.select" {
            let value = value?;
            if value == "__none__" {
                return None;
            }
            return Some(DesktopAction::SelectWorkspace {
                workspace_id: WorkspaceId::new(value),
            });
        }
        if action == "workspace.git.refresh" {
            return Some(DesktopAction::LoadWorkspaceGit {
                workspace_id: self.workspace_id.clone()?,
                diff_query: WorkspaceGitDiffQuery::default(),
            });
        }
        let path = action.strip_prefix("file.open:")?;
        Some(DesktopAction::OpenFile {
            workspace_id: self.workspace_id.clone()?,
            path: decode_action_value(path),
        })
    }
}

fn git_projection(state: &DesktopReadModel) -> UiNode {
    let Some(workspace_id) = state.selected_workspace_id.as_ref() else {
        return UiNode::text("Select a workspace to inspect Git state");
    };
    let mut rows = vec![UiNode::row(vec![
        UiNode::badge("GIT", BadgeTone::Root),
        UiNode::button("workspace.git.refresh", "Refresh", "workspace.git.refresh"),
    ])];
    match state.git_status_for_workspace(workspace_id) {
        None => rows.push(UiNode::text("Git projection has not loaded yet")),
        Some(status) if !status.repository => {
            rows.push(UiNode::text("Workspace is not a Git repository"));
        }
        Some(status) => {
            let branch = status.branch.as_ref();
            rows.push(UiNode::row(vec![
                UiNode::text(
                    branch
                        .and_then(|value| value.head.clone())
                        .unwrap_or_else(|| "detached / unborn".to_owned()),
                ),
                UiNode::badge(
                    if status.clean {
                        "CLEAN".to_owned()
                    } else {
                        format!("{} CHANGED", status.entries.len())
                    },
                    if status.clean {
                        BadgeTone::Success
                    } else {
                        BadgeTone::Warning
                    },
                ),
                UiNode::badge(
                    format!(
                        "↑{} ↓{}",
                        branch.map_or(0, |value| value.ahead),
                        branch.map_or(0, |value| value.behind)
                    ),
                    BadgeTone::Neutral,
                ),
            ]));
            if status.truncated {
                rows.push(UiNode::badge("STATUS TRUNCATED", BadgeTone::Warning));
            }
            if let Some(diff) = state.git_diff_for_selected_workspace() {
                rows.push(UiNode::text(format!(
                    "{} diff · {} B{}",
                    if diff.staged {
                        "Staged"
                    } else {
                        "Working tree"
                    },
                    diff.output_bytes,
                    if diff.truncated { " · truncated" } else { "" }
                )));
            }
        }
    }
    UiNode::column(rows).with_id("workspace.git")
}

struct ConversationBrowser {
    workspace_id: Option<WorkspaceId>,
    show_create: bool,
    query: String,
    create_title: String,
    initial_message: String,
    root_agent_definition_id: String,
    model_profile: String,
    budget_usd: String,
}

impl Default for ConversationBrowser {
    fn default() -> Self {
        Self {
            workspace_id: None,
            show_create: false,
            query: String::new(),
            create_title: "New conversation".to_owned(),
            initial_message: String::new(),
            root_agent_definition_id: "__builtin__".to_owned(),
            model_profile: "logical/reasoning-large".to_owned(),
            budget_usd: "5.00".to_owned(),
        }
    }
}

impl WidgetBehavior for ConversationBrowser {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.workspace_id = state.selected_workspace_id.clone();
        let mut runs = state.runs_for_selected_workspace();
        runs.sort_by_key(|run| std::cmp::Reverse(run.updated_at.as_str()));
        let query = self.query.trim().to_lowercase();
        runs.retain(|run| {
            query.is_empty()
                || run.title.to_lowercase().contains(&query)
                || run.state.as_str().to_lowercase().contains(&query)
                || run.root_agent.to_lowercase().contains(&query)
        });
        let selected = state.selected_run_id.as_ref();
        let mut agent_options = vec![SelectOption::new("__builtin__", "Built-in root architect")];
        agent_options.extend(
            state
                .agent_definitions
                .iter()
                .filter(|definition| definition.status == "active")
                .filter_map(|definition| {
                    definition
                        .id
                        .as_ref()
                        .map(|id| SelectOption::new(id.to_string(), definition.title.clone()))
                }),
        );
        if !agent_options
            .iter()
            .any(|option| option.value == self.root_agent_definition_id)
        {
            self.root_agent_definition_id = "__builtin__".to_owned();
        }
        let mut profiles: BTreeSet<String> = state
            .models
            .iter()
            .filter(|model| model.enabled)
            .flat_map(|model| model.profiles.iter().cloned())
            .collect();
        profiles.insert(self.model_profile.clone());
        let profile_options = profiles
            .into_iter()
            .map(|profile| SelectOption::new(profile.clone(), profile))
            .collect();
        let valid_budget = self
            .budget_usd
            .parse::<f64>()
            .is_ok_and(|value| (0.0..=100_000.0).contains(&value));
        let rows = runs
            .iter()
            .map(|run| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(run.title.clone()),
                        UiNode::badge(run.state.as_str(), state_tone(run.state.as_str())),
                    ]),
                    UiNode::text(format!(
                        "{} · {} agent{}",
                        run.updated_at,
                        state
                            .agents
                            .values()
                            .filter(|agent| agent.run_id == run.id)
                            .count(),
                        if state
                            .agents
                            .values()
                            .filter(|agent| agent.run_id == run.id)
                            .count()
                            == 1
                        {
                            ""
                        } else {
                            "s"
                        }
                    )),
                    UiNode::button(
                        format!("conversation.open.{}", run.id),
                        if selected == Some(&run.id) {
                            "Current"
                        } else {
                            "Open"
                        },
                        format!("conversation.open:{}", run.id),
                    ),
                ])
                .with_id(format!("conversation.row.{}", run.id))
            })
            .collect();
        let create_pending = state.pending_actions.values().any(|pending| {
            matches!(&pending.action, DesktopAction::CreateRun { .. })
                && operation_active(&pending.state)
        });
        let mut children = vec![UiNode::row(vec![
            UiNode::text_input(
                "conversation.search",
                "Search runs",
                &self.query,
                "Title, state, or root agent",
                "conversation.search",
            ),
            UiNode::button(
                "conversation.create.toggle",
                if self.show_create { "Close" } else { "New run" },
                "conversation.create.toggle",
            ),
        ])];
        if self.show_create {
            children.push(UiNode::panel(
                "conversation.create",
                "New conversation",
                Some("Creates a backend-authoritative run and opens it immediately".to_owned()),
                vec![
                    UiNode::text_input(
                        "conversation.create.title",
                        "Title",
                        &self.create_title,
                        "What are we working on?",
                        "conversation.create.title",
                    ),
                    UiNode::text_input(
                        "conversation.create.message",
                        "Initial message (optional)",
                        &self.initial_message,
                        "Start the first turn after creation",
                        "conversation.create.message",
                    ),
                    UiNode::select(
                        "conversation.create.agent",
                        "Root agent",
                        self.root_agent_definition_id.clone(),
                        agent_options,
                        "conversation.create.agent",
                    ),
                    UiNode::select(
                        "conversation.create.profile",
                        "Model profile",
                        self.model_profile.clone(),
                        profile_options,
                        "conversation.create.profile",
                    ),
                    UiNode::text_input(
                        "conversation.create.budget",
                        "Budget USD",
                        &self.budget_usd,
                        "5.00",
                        "conversation.create.budget",
                    ),
                    command_button(
                        "conversation.create.submit",
                        if create_pending {
                            "Creating…"
                        } else {
                            "Create and open"
                        },
                        "conversation.create.submit",
                        self.workspace_id.is_none()
                            || self.create_title.trim().is_empty()
                            || !valid_budget
                            || create_pending,
                    ),
                ],
            ));
        }
        children.push(UiNode::scroll(
            ScrollAxis::Vertical,
            empty_or_list(
                "conversations.list",
                "Workspace runs",
                if self.workspace_id.is_none() {
                    "Select a workspace to see its runs"
                } else if self.query.trim().is_empty() {
                    "No conversations in this workspace"
                } else {
                    "No conversations match this search"
                },
                rows,
            ),
        ));
        UiNode::panel(
            "widget.conversations",
            "Workspace conversations",
            Some(format!(
                "{} run{} · projections remain backend-authoritative",
                runs.len(),
                if runs.len() == 1 { "" } else { "s" }
            )),
            children,
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        match action {
            "conversation.create.toggle" => {
                self.show_create = !self.show_create;
                None
            }
            "conversation.search" => {
                self.query = value.unwrap_or_default().to_owned();
                None
            }
            "conversation.create.title" => {
                self.create_title = value.unwrap_or_default().to_owned();
                None
            }
            "conversation.create.message" => {
                self.initial_message = value.unwrap_or_default().to_owned();
                None
            }
            "conversation.create.agent" => {
                self.root_agent_definition_id = value.unwrap_or("__builtin__").to_owned();
                None
            }
            "conversation.create.profile" => {
                self.model_profile = value.unwrap_or_default().to_owned();
                None
            }
            "conversation.create.budget" => {
                self.budget_usd = value.unwrap_or_default().to_owned();
                None
            }
            "conversation.create.submit" => {
                let workspace_id = self.workspace_id.clone()?;
                let title = self.create_title.trim().to_owned();
                let budget_usd = self.budget_usd.parse::<f64>().ok()?;
                if title.is_empty() || !(0.0..=100_000.0).contains(&budget_usd) {
                    return None;
                }
                let initial_message = non_empty(&self.initial_message);
                let root_agent_definition_id = (self.root_agent_definition_id != "__builtin__")
                    .then(|| AgentDefinitionId::new(self.root_agent_definition_id.clone()));
                self.show_create = false;
                Some(DesktopAction::CreateRun {
                    workspace_id,
                    request: Box::new(CreateRun {
                        title,
                        initial_message,
                        root_agent: "root-architect".to_owned(),
                        root_agent_definition_id,
                        model_profile: self.model_profile.trim().to_owned(),
                        budget_usd,
                    }),
                })
            }
            _ => action
                .strip_prefix("conversation.open:")
                .map(|id| DesktopAction::SelectRun {
                    run_id: RunId::new(id),
                }),
        }
    }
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

fn operation_active(state: &desktop_state::PendingState) -> bool {
    !matches!(state, desktop_state::PendingState::Failed { .. })
}

fn non_empty(value: &str) -> Option<String> {
    (!value.trim().is_empty()).then(|| value.trim().to_owned())
}

fn encode_action_value(value: &str) -> String {
    value
        .as_bytes()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn decode_action_value(value: &str) -> String {
    let bytes = value.as_bytes();
    let mut decoded = Vec::with_capacity(bytes.len() / 2);
    for pair in bytes.chunks_exact(2) {
        let Ok(hex) = std::str::from_utf8(pair) else {
            return String::new();
        };
        let Ok(byte) = u8::from_str_radix(hex, 16) else {
            return String::new();
        };
        decoded.push(byte);
    }
    String::from_utf8(decoded).unwrap_or_default()
}

fn stable_path_id(path: &str) -> String {
    // Stable FNV-1a keeps IDs bounded while avoiding collisions between long
    // nested paths that share the same encoded prefix.
    let hash = path
        .as_bytes()
        .iter()
        .fold(0xcbf29ce484222325_u64, |hash, byte| {
            (hash ^ u64::from(*byte)).wrapping_mul(0x100000001b3)
        });
    format!("{hash:016x}")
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

    #[test]
    fn empty_workspace_form_emits_a_typed_create_action() {
        let instance = WidgetInstanceId::from("workspace-test");
        let mut widget = WorkspaceBrowser::default();
        assert!(
            widget
                .handle_event(
                    &instance,
                    &changed(&instance, "workspace.create.name", "Operator workspace")
                )
                .is_none()
        );
        let action = widget
            .handle_event(&instance, &activated(&instance, "workspace.create.submit"))
            .expect("create action");
        assert_eq!(
            action,
            DesktopAction::CreateWorkspace {
                request: CreateWorkspace {
                    name: "Operator workspace".into(),
                    root_path: None,
                },
            }
        );
    }

    #[test]
    fn conversation_form_uses_the_selected_workspace_and_safe_defaults() {
        let instance = WidgetInstanceId::from("conversation-test");
        let workspace_id = WorkspaceId::new("ws_first");
        let mut widget = ConversationBrowser {
            workspace_id: Some(workspace_id.clone()),
            ..ConversationBrowser::default()
        };
        assert!(
            widget
                .handle_event(
                    &instance,
                    &changed(&instance, "conversation.create.title", "First run"),
                )
                .is_none()
        );
        let action = widget
            .handle_event(
                &instance,
                &activated(&instance, "conversation.create.submit"),
            )
            .expect("create action");
        match action {
            DesktopAction::CreateRun {
                workspace_id: actual_workspace,
                request,
            } => {
                assert_eq!(actual_workspace, workspace_id);
                assert_eq!(request.title, "First run");
                assert_eq!(request.root_agent, "root-architect");
                assert_eq!(request.root_agent_definition_id, None);
                assert_eq!(request.model_profile, "logical/reasoning-large");
                assert_eq!(request.budget_usd, 5.0);
            }
            other => panic!("unexpected action: {other:?}"),
        }
    }
}
