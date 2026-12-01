use desktop_components::{BadgeTone, UiNode};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel, ResourceClass, ResourceState};

use crate::common::state_tone;

pub(super) struct ModelsPageFactory;

impl ConfigPageFactory for ModelsPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("models")
    }

    fn label(&self) -> &'static str {
        "Models"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::COMMAND
    }

    fn order(&self) -> i32 {
        25
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(ModelsPage {
            id: ConfigPageId::from("models"),
        })
    }
}

struct ModelsPage {
    id: ConfigPageId,
}

impl ConfigPage for ModelsPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        let provider_rows = state
            .model_providers
            .values()
            .map(|provider| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(provider.title.clone()),
                        UiNode::badge(
                            if provider.adapter_registered {
                                "ADAPTER READY"
                            } else {
                                "ADAPTER MISSING"
                            },
                            if provider.adapter_registered {
                                BadgeTone::Success
                            } else {
                                BadgeTone::Danger
                            },
                        ),
                        UiNode::badge(
                            if provider.credential_configured {
                                "CREDENTIAL READY"
                            } else if provider.local {
                                "LOCAL"
                            } else {
                                "CREDENTIAL REQUIRED"
                            },
                            if provider.credential_configured || provider.local {
                                BadgeTone::Success
                            } else {
                                BadgeTone::Warning
                            },
                        ),
                    ]),
                    UiNode::text(provider.description.clone()),
                    UiNode::text(format!(
                        "{} · {} registered model{} · secret source {}",
                        provider.id,
                        provider.model_count,
                        if provider.model_count == 1 { "" } else { "s" },
                        provider.credential_env
                    )),
                ])
                .with_id(format!("models.provider.{}", stable_id(&provider.id)))
            })
            .collect();

        let model_rows = state
            .models
            .iter()
            .map(|model| {
                let route = model.selection();
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(route.clone()),
                        UiNode::badge(
                            if model.enabled { "ENABLED" } else { "DISABLED" },
                            if model.enabled {
                                BadgeTone::Success
                            } else {
                                BadgeTone::Neutral
                            },
                        ),
                        UiNode::badge(
                            if model.healthy {
                                "HEALTHY"
                            } else {
                                "UNHEALTHY"
                            },
                            state_tone(if model.healthy { "healthy" } else { "failed" }),
                        ),
                        UiNode::badge(
                            if model.local { "LOCAL" } else { "REMOTE" },
                            BadgeTone::Info,
                        ),
                    ]),
                    UiNode::text(format!(
                        "{} context tokens · priority {} · input ${:.2}/M · output ${:.2}/M",
                        model.context_tokens,
                        model.priority,
                        model.cost_input_per_million,
                        model.cost_output_per_million
                    )),
                    UiNode::text(format!(
                        "Profiles: {} · Capabilities: {}",
                        display_values(&model.profiles),
                        display_values(&model.capabilities)
                    )),
                ])
                .with_id(format!("models.route.{}", stable_id(&route)))
            })
            .collect();

        let discovered_rows = state
            .discovered_models
            .iter()
            .flat_map(|(provider, models)| {
                models.iter().map(move |model| {
                    UiNode::row(vec![
                        UiNode::text(format!("{provider}:{}", model.id)),
                        UiNode::text(model.name.clone()),
                        UiNode::badge(format!("{} ctx", model.context_length), BadgeTone::Neutral),
                        UiNode::badge(
                            if model.local { "LOCAL" } else { "DISCOVERED" },
                            BadgeTone::Info,
                        ),
                    ])
                    .with_id(format!(
                        "models.discovered.{}",
                        stable_id(&format!("{provider}:{}", model.id))
                    ))
                })
            })
            .collect();

        let mut children = vec![resource_notice(state)];
        children.extend([
            UiNode::row(vec![
                UiNode::badge(
                    format!("{} PROVIDERS", state.model_providers.len()),
                    BadgeTone::Info,
                ),
                UiNode::badge(format!("{} ROUTES", state.models.len()), BadgeTone::Info),
                UiNode::badge(
                    format!(
                        "{} HEALTHY",
                        state.models.iter().filter(|model| model.healthy).count()
                    ),
                    BadgeTone::Success,
                ),
            ]),
            list_or_empty(
                "config.models.providers",
                "Provider catalog",
                "No providers were reported by the control plane",
                provider_rows,
            ),
            list_or_empty(
                "config.models.routes",
                "Registered model routes",
                "No model routes are registered",
                model_rows,
            ),
            list_or_empty(
                "config.models.discovered",
                "Discovered models",
                "Run provider discovery to populate unregistered models",
                discovered_rows,
            ),
        ]);
        UiNode::column(children).with_id("config.models")
    }

    fn handle_event(&mut self, _event: &desktop_components::UiEvent) -> Option<DesktopAction> {
        None
    }
}

fn resource_notice(state: &DesktopReadModel) -> UiNode {
    match state.resource_state(ResourceClass::Models) {
        Some(ResourceState::Loading) => UiNode::badge("LOADING MODEL CATALOG", BadgeTone::Info),
        Some(ResourceState::Unavailable { reason }) => UiNode::column(vec![
            UiNode::badge("MODEL CATALOG UNAVAILABLE", BadgeTone::Warning),
            UiNode::text(reason.clone()),
        ]),
        Some(ResourceState::Failed { reason }) => UiNode::column(vec![
            UiNode::badge("MODEL CATALOG FAILED", BadgeTone::Danger),
            UiNode::text(reason.clone()),
        ]),
        Some(ResourceState::Stale { reason }) => UiNode::column(vec![
            UiNode::badge("MODEL CATALOG STALE", BadgeTone::Warning),
            UiNode::text(reason.clone()),
        ]),
        Some(ResourceState::Ready) | None => {
            UiNode::badge("BACKEND-AUTHORITATIVE CATALOG", BadgeTone::Success)
        }
    }
}

fn list_or_empty(id: &str, label: &str, empty: &str, rows: Vec<UiNode>) -> UiNode {
    if rows.is_empty() {
        UiNode::column(vec![UiNode::text(label), UiNode::text(empty)])
            .with_id(format!("{id}.empty"))
    } else {
        UiNode::list(id, label, rows)
    }
}

fn display_values(values: &[String]) -> String {
    if values.is_empty() {
        "none reported".to_owned()
    } else {
        values.join(", ")
    }
}

fn stable_id(value: &str) -> String {
    value
        .bytes()
        .fold(0xcbf29ce484222325_u64, |hash, byte| {
            (hash ^ u64::from(byte)).wrapping_mul(0x100000001b3)
        })
        .to_string()
}
