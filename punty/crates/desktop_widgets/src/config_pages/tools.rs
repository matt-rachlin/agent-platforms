use std::collections::BTreeMap;

use desktop_components::{BadgeTone, UiNode};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel};

use crate::common::state_tone;

pub(super) struct ToolsPageFactory;

impl ConfigPageFactory for ToolsPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("tools")
    }

    fn label(&self) -> &'static str {
        "Tools"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::TOOLS
    }

    fn order(&self) -> i32 {
        10
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(ToolsPage::default())
    }
}

struct ToolsPage {
    id: ConfigPageId,
    enabled: BTreeMap<String, bool>,
}

impl Default for ToolsPage {
    fn default() -> Self {
        Self {
            id: ConfigPageId::from("tools"),
            enabled: BTreeMap::new(),
        }
    }
}

impl ConfigPage for ToolsPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        self.enabled = state
            .tools
            .iter()
            .map(|(name, tool)| (name.clone(), tool.enabled))
            .collect();
        let rows = state
            .tools
            .values()
            .map(|tool| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(tool.title.clone()),
                        UiNode::badge(
                            if tool.enabled { "ENABLED" } else { "DISABLED" },
                            state_tone(if tool.enabled { "healthy" } else { "disabled" }),
                        ),
                        UiNode::badge(tool.side_effect.clone(), BadgeTone::Warning),
                    ]),
                    UiNode::text(format!(
                        "{} · {} · {}",
                        tool.name, tool.execution_backend, tool.version
                    )),
                    UiNode::text(tool.description.clone()),
                    UiNode::button(
                        format!("tools.toggle.{}", encode(&tool.name)),
                        if tool.enabled { "Disable" } else { "Enable" },
                        format!("tools.toggle:{}", encode(&tool.name)),
                    ),
                ])
                .with_id(format!("tools.row.{}", encode(&tool.name)))
            })
            .collect();
        UiNode::column(vec![
            UiNode::row(vec![
                UiNode::badge(format!("{} registered", state.tools.len()), BadgeTone::Info),
                UiNode::text("Global availability; effective agent grants remain server policy"),
            ]),
            UiNode::list("config.tools.list", "Tool catalog", rows),
        ])
        .with_id("config.tools")
    }

    fn handle_event(&mut self, event: &desktop_components::UiEvent) -> Option<DesktopAction> {
        let action = action(event)?;
        let name = decode(action.strip_prefix("tools.toggle:")?);
        let enabled = !self.enabled.get(&name).copied().unwrap_or(false);
        Some(DesktopAction::SetToolEnabled {
            tool_name: name,
            enabled,
        })
    }
}

fn action(event: &desktop_components::UiEvent) -> Option<&str> {
    match event {
        desktop_components::UiEvent::Activated { action, .. }
        | desktop_components::UiEvent::ValueChanged { action, .. }
        | desktop_components::UiEvent::Submitted { action, .. }
        | desktop_components::UiEvent::SelectionChanged { action, .. } => Some(action.as_str()),
        desktop_components::UiEvent::FocusChanged { .. } => None,
    }
}

pub(super) fn encode(value: &str) -> String {
    value
        .as_bytes()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

pub(super) fn decode(value: &str) -> String {
    let mut bytes = Vec::new();
    for chunk in value.as_bytes().chunks_exact(2) {
        let Ok(text) = std::str::from_utf8(chunk) else {
            return String::new();
        };
        let Ok(byte) = u8::from_str_radix(text, 16) else {
            return String::new();
        };
        bytes.push(byte);
    }
    String::from_utf8(bytes).unwrap_or_default()
}
