use std::collections::BTreeMap;

use desktop_api::{
    AgentCapabilities, AgentDefinition, AgentDefinitionId, AgentInstructions, AgentModelPolicy,
};
use desktop_components::{BadgeTone, SelectOption, UiEvent, UiNode};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel};

pub(super) struct AgentsPageFactory;

impl ConfigPageFactory for AgentsPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("agent")
    }

    fn label(&self) -> &'static str {
        "Agent"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::AGENT
    }

    fn order(&self) -> i32 {
        30
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(AgentsPage::default())
    }
}

struct AgentsPage {
    id: ConfigPageId,
    selected_id: Option<AgentDefinitionId>,
    definitions: BTreeMap<AgentDefinitionId, AgentDefinition>,
    name: String,
    title: String,
    description: String,
    system: String,
    task_template: String,
    profile: String,
    model_selection: String,
    maximum_side_effect: String,
    tools: String,
}

impl Default for AgentsPage {
    fn default() -> Self {
        let mut page = Self {
            id: ConfigPageId::from("agent"),
            selected_id: None,
            definitions: BTreeMap::new(),
            name: String::new(),
            title: String::new(),
            description: String::new(),
            system: String::new(),
            task_template: String::new(),
            profile: "logical/general".to_owned(),
            model_selection: String::new(),
            maximum_side_effect: "read_only".to_owned(),
            tools: String::new(),
        };
        page.reset_form();
        page
    }
}

impl ConfigPage for AgentsPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        self.definitions = state
            .agent_definitions
            .iter()
            .filter_map(|definition| definition.id.clone().map(|id| (id, definition.clone())))
            .collect();
        if self
            .selected_id
            .as_ref()
            .is_some_and(|id| !self.definitions.contains_key(id))
        {
            self.selected_id = None;
            self.reset_form();
        }
        let selected_value = self
            .selected_id
            .as_ref()
            .map(ToString::to_string)
            .unwrap_or_else(|| "__new__".to_owned());
        let mut definitions: Vec<_> = state
            .agent_definitions
            .iter()
            .filter_map(|definition| {
                definition.id.as_ref().map(|id| {
                    SelectOption::new(
                        id.to_string(),
                        format!("{} · {}", definition.title, definition.status),
                    )
                })
            })
            .collect();
        definitions.insert(0, SelectOption::new("__new__", "New agent"));
        let form = UiNode::column(vec![
            UiNode::row(vec![
                UiNode::select(
                    "agent.definition",
                    "Existing definition",
                    selected_value,
                    definitions,
                    "agent.definition",
                ),
                UiNode::button("agent.new", "New agent", "agent.new"),
            ]),
            UiNode::row(vec![
                field("agent.name", "Machine name", &self.name, "research-analyst"),
                field(
                    "agent.title",
                    "Display title",
                    &self.title,
                    "Research analyst",
                ),
            ]),
            field(
                "agent.description",
                "Purpose",
                &self.description,
                "What this agent owns and when it should be used",
            ),
            field(
                "agent.system",
                "System instructions",
                &self.system,
                "Bounded, explicit operating instructions",
            ),
            field(
                "agent.task_template",
                "Task template",
                &self.task_template,
                "Optional task-specific template",
            ),
            UiNode::row(vec![
                field(
                    "agent.profile",
                    "Default routing profile",
                    &self.profile,
                    "logical/general",
                ),
                field(
                    "agent.model",
                    "Exact model override",
                    &self.model_selection,
                    "Inherit run when empty",
                ),
            ]),
            UiNode::row(vec![
                UiNode::select(
                    "agent.side_effect",
                    "Maximum side effect",
                    self.maximum_side_effect.clone(),
                    [
                        "read_only",
                        "workspace_write",
                        "external_read",
                        "external_write",
                        "host_control",
                        "credentialed_action",
                        "destructive",
                    ]
                    .into_iter()
                    .map(|value| SelectOption::new(value, value.replace('_', " ")))
                    .collect(),
                    "agent.side_effect",
                ),
                field(
                    "agent.tools",
                    "Granted tool IDs",
                    &self.tools,
                    "workspace.read, web.search",
                ),
            ]),
            UiNode::row(vec![
                form_button(
                    "agent.save",
                    if self.selected_id.is_some() {
                        "Save revision"
                    } else {
                        "Create agent"
                    },
                    self.name.trim().is_empty()
                        || self.title.trim().is_empty()
                        || self.system.trim().is_empty(),
                ),
                form_button("agent.retire", "Retire", self.selected_id.is_none()),
            ]),
        ]);
        let cards = state
            .agent_definitions
            .iter()
            .map(|definition| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(definition.title.clone()),
                        UiNode::badge(
                            definition.status.clone(),
                            if definition.status == "active" {
                                BadgeTone::Success
                            } else {
                                BadgeTone::Warning
                            },
                        ),
                    ]),
                    UiNode::text(format!(
                        "{} · {} tools · model {}",
                        definition.name,
                        definition.capabilities.tools.len(),
                        definition
                            .model_policy
                            .model_selection
                            .as_deref()
                            .unwrap_or("inherits run")
                    )),
                    UiNode::text(definition.description.clone()),
                ])
            })
            .collect();
        UiNode::column(vec![
            UiNode::panel(
                "config.agent.editor",
                "Structured agent definition",
                Some("Python validates revisions, grants, and model compatibility".to_owned()),
                vec![form],
            ),
            UiNode::list("config.agent.list", "Agent definitions", cards),
        ])
        .with_id("config.agent")
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let (action, value) = event_parts(event)?;
        match action {
            "agent.definition" => {
                let value = value?;
                if value == "__new__" {
                    self.selected_id = None;
                    self.reset_form();
                    return None;
                }
                let id = AgentDefinitionId::new(value);
                self.selected_id = Some(id.clone());
                if let Some(definition) = self.definitions.get(&id).cloned() {
                    self.load_definition(&definition);
                }
                None
            }
            "agent.new" => {
                self.selected_id = None;
                self.reset_form();
                None
            }
            "agent.name" => assign(&mut self.name, value),
            "agent.title" => assign(&mut self.title, value),
            "agent.description" => assign(&mut self.description, value),
            "agent.system" => assign(&mut self.system, value),
            "agent.task_template" => assign(&mut self.task_template, value),
            "agent.profile" => assign(&mut self.profile, value),
            "agent.model" => assign(&mut self.model_selection, value),
            "agent.side_effect" => assign(&mut self.maximum_side_effect, value),
            "agent.tools" => assign(&mut self.tools, value),
            "agent.save" => {
                let definition = Box::new(self.definition());
                Some(if let Some(definition_id) = self.selected_id.clone() {
                    DesktopAction::ReplaceAgentDefinition {
                        definition_id,
                        definition,
                    }
                } else {
                    DesktopAction::CreateAgentDefinition { definition }
                })
            }
            "agent.retire" => Some(DesktopAction::RetireAgentDefinition {
                definition_id: self.selected_id.clone()?,
            }),
            _ => None,
        }
    }
}

impl AgentsPage {
    fn reset_form(&mut self) {
        self.name.clear();
        self.title.clear();
        self.description.clear();
        self.system.clear();
        self.task_template.clear();
        self.profile = "logical/general".to_owned();
        self.model_selection.clear();
        self.maximum_side_effect = "read_only".to_owned();
        self.tools.clear();
    }

    fn load_definition(&mut self, definition: &AgentDefinition) {
        self.name.clone_from(&definition.name);
        self.title.clone_from(&definition.title);
        self.description.clone_from(&definition.description);
        self.system.clone_from(&definition.instructions.system);
        self.task_template = definition
            .instructions
            .task_template
            .clone()
            .unwrap_or_default();
        self.profile.clone_from(&definition.model_policy.profile);
        self.model_selection = definition
            .model_policy
            .model_selection
            .clone()
            .unwrap_or_default();
        self.maximum_side_effect
            .clone_from(&definition.capabilities.maximum_side_effect);
        self.tools = definition.capabilities.tools.join(", ");
    }

    fn definition(&self) -> AgentDefinition {
        let previous = self
            .selected_id
            .as_ref()
            .and_then(|id| self.definitions.get(id));
        AgentDefinition {
            id: self.selected_id.clone(),
            schema_version: previous.map_or(1, |value| value.schema_version),
            version: previous.and_then(|value| value.version.clone()),
            name: self.name.trim().to_owned(),
            title: self.title.trim().to_owned(),
            description: self.description.trim().to_owned(),
            source: previous
                .map(|value| value.source.clone())
                .unwrap_or_else(|| "operator".to_owned()),
            status: "active".to_owned(),
            instructions: AgentInstructions {
                system: self.system.trim().to_owned(),
                task_template: non_empty(&self.task_template),
                modules: previous
                    .map(|value| value.instructions.modules.clone())
                    .unwrap_or_default(),
                examples: previous
                    .map(|value| value.instructions.examples.clone())
                    .unwrap_or_default(),
                extra: previous
                    .map(|value| value.instructions.extra.clone())
                    .unwrap_or_default(),
            },
            model_policy: AgentModelPolicy {
                profile: self.profile.trim().to_owned(),
                model_selection: non_empty(&self.model_selection),
                extra: previous
                    .map(|value| value.model_policy.extra.clone())
                    .unwrap_or_default(),
            },
            capabilities: AgentCapabilities {
                tools: split_csv(&self.tools),
                maximum_side_effect: self.maximum_side_effect.clone(),
                connection_ids: previous
                    .map(|value| value.capabilities.connection_ids.clone())
                    .unwrap_or_default(),
                mcp_servers: previous
                    .map(|value| value.capabilities.mcp_servers.clone())
                    .unwrap_or_default(),
                api_scopes: previous
                    .map(|value| value.capabilities.api_scopes.clone())
                    .unwrap_or_default(),
                extra: previous
                    .map(|value| value.capabilities.extra.clone())
                    .unwrap_or_default(),
            },
            extra: previous
                .map(|value| value.extra.clone())
                .unwrap_or_default(),
        }
    }
}

fn field(id: &str, label: &str, value: &str, placeholder: &str) -> UiNode {
    UiNode::text_input(id, label, value, placeholder, id)
}

fn form_button(id: &str, label: &str, disabled: bool) -> UiNode {
    let mut button = UiNode::button(id, label, id);
    if let desktop_components::UiNodeKind::Button {
        disabled: current, ..
    } = &mut button.kind
    {
        *current = disabled;
    }
    button.semantics.disabled = disabled;
    button
}

fn event_parts(event: &UiEvent) -> Option<(&str, Option<&str>)> {
    match event {
        UiEvent::Activated { action, .. } => Some((action.as_str(), None)),
        UiEvent::ValueChanged { action, value, .. }
        | UiEvent::Submitted { action, value, .. }
        | UiEvent::SelectionChanged { action, value, .. } => {
            Some((action.as_str(), Some(value.as_str())))
        }
        UiEvent::FocusChanged { .. } => None,
    }
}

fn assign(target: &mut String, value: Option<&str>) -> Option<DesktopAction> {
    *target = value.unwrap_or_default().to_owned();
    None
}

fn non_empty(value: &str) -> Option<String> {
    (!value.trim().is_empty()).then(|| value.trim().to_owned())
}

fn split_csv(value: &str) -> Vec<String> {
    value
        .split(',')
        .map(str::trim)
        .filter(|item| !item.is_empty())
        .map(str::to_owned)
        .collect()
}
