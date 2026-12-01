use desktop_components::{BadgeTone, SelectOption, UiEvent, UiNode, UiNodeKind};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel, LocalPreferences};

use crate::common::state_tone;

pub(super) struct ConfPageFactory;

impl ConfigPageFactory for ConfPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("conf")
    }

    fn label(&self) -> &'static str {
        "Conf"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::SETTINGS
    }

    fn order(&self) -> i32 {
        50
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(ConfPage::default())
    }
}

struct ConfPage {
    id: ConfigPageId,
    loaded: bool,
    preferences: LocalPreferences,
}

impl Default for ConfPage {
    fn default() -> Self {
        Self {
            id: ConfigPageId::from("conf"),
            loaded: false,
            preferences: LocalPreferences::default(),
        }
    }
}

impl ConfigPage for ConfPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        if !self.loaded {
            self.preferences = state.local_preferences.clone();
            self.loaded = true;
        }
        let health = state.health.as_ref();
        let capabilities = state.capabilities.as_ref();
        let feature_rows = capabilities
            .into_iter()
            .flat_map(|value| value.features.iter())
            .map(|(name, value)| {
                let status = if value.as_bool() == Some(true) {
                    "available"
                } else if value.as_bool() == Some(false) {
                    "unavailable"
                } else {
                    "reported"
                };
                UiNode::row(vec![
                    UiNode::text(name.clone()),
                    UiNode::badge(status, state_tone(status)),
                    UiNode::text(value.to_string()),
                ])
            })
            .collect();
        UiNode::column(vec![
            UiNode::panel(
                "config.conf.preferences",
                "Desktop preferences",
                Some("Saved privately under XDG config; restart applies endpoint or layout changes".to_owned()),
                vec![
                    UiNode::text_input(
                        "conf.endpoint",
                        "Backend endpoint",
                        &self.preferences.endpoint,
                        "http://127.0.0.1:8000",
                        "conf.endpoint",
                    ),
                    UiNode::row(vec![
                        UiNode::select(
                            "conf.layout",
                            "Startup layout",
                            self.preferences.layout_id.clone(),
                            vec![
                                SelectOption::new("default-workbench", "Default workbench"),
                                SelectOption::new("focus-transcript", "Focus transcript"),
                            ],
                            "conf.layout",
                        ),
                        UiNode::select(
                            "conf.notifications",
                            "Desktop notifications",
                            if self.preferences.notifications_enabled {
                                "enabled"
                            } else {
                                "disabled"
                            },
                            vec![
                                SelectOption::new("enabled", "Enabled"),
                                SelectOption::new("disabled", "Disabled"),
                            ],
                            "conf.notifications",
                        ),
                        UiNode::select(
                            "conf.log_level",
                            "Desktop log level",
                            self.preferences.log_level.clone(),
                            ["error", "warn", "info", "debug", "trace"]
                                .into_iter()
                                .map(|value| SelectOption::new(value, value))
                                .collect(),
                            "conf.log_level",
                        ),
                    ]),
                    UiNode::row(vec![
                        UiNode::badge(
                            format!("THEME · {}", self.preferences.theme_id),
                            BadgeTone::Info,
                        ),
                        UiNode::badge(
                            format!("DENSITY · {}", self.preferences.density_id),
                            BadgeTone::Neutral,
                        ),
                    ]),
                    save_button(self.preferences.endpoint.trim().is_empty()),
                ],
            ),
            UiNode::panel(
                "config.conf.connection",
                "Backend authority",
                Some("Desktop credentials come from the environment and are never persisted".to_owned()),
                vec![
                    UiNode::row(vec![
                        UiNode::badge(
                            format!("{:?}", state.connection),
                            state_tone(&format!("{:?}", state.connection).to_lowercase()),
                        ),
                        UiNode::text(
                            health
                                .map(|value| format!(
                                    "{} · {} · {}",
                                    value.mode, value.database_backend, value.database
                                ))
                                .unwrap_or_else(|| "Health not loaded".to_owned()),
                        ),
                    ]),
                    UiNode::badge(
                        "LOCAL LAYOUTS ARE VERSIONED XDG STATE",
                        BadgeTone::Info,
                    ),
                    UiNode::text(
                        "Server policy, credentials, model catalogs, tools, and workspaces remain Python-owned. The desktop stores only presentation preferences and layout state.",
                    ),
                ],
            ),
            UiNode::list("config.conf.features", "Reported capabilities", feature_rows),
        ])
        .with_id("config.conf")
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let (action, value) = event_parts(event)?;
        match action {
            "conf.endpoint" => assign(&mut self.preferences.endpoint, value),
            "conf.layout" => assign(&mut self.preferences.layout_id, value),
            "conf.notifications" => {
                self.preferences.notifications_enabled = value? == "enabled";
                None
            }
            "conf.log_level" => assign(&mut self.preferences.log_level, value),
            "conf.save" => Some(DesktopAction::UpdateLocalPreferences {
                preferences: self.preferences.clone(),
            }),
            _ => None,
        }
    }
}

fn save_button(disabled: bool) -> UiNode {
    let mut button = UiNode::button("conf.save", "Save desktop preferences", "conf.save");
    if let UiNodeKind::Button {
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
