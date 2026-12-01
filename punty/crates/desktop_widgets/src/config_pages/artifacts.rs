use desktop_api::ArtifactId;
use desktop_components::{BadgeTone, UiEvent, UiNode};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel, ResourceClass, ResourceState};

pub(super) struct ArtifactsPageFactory;

impl ConfigPageFactory for ArtifactsPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("artifacts")
    }

    fn label(&self) -> &'static str {
        "Artifacts"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::FILE
    }

    fn order(&self) -> i32 {
        35
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(ArtifactsPage {
            id: ConfigPageId::from("artifacts"),
        })
    }
}

struct ArtifactsPage {
    id: ConfigPageId,
}

impl ConfigPage for ArtifactsPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        let mut artifacts: Vec<_> = state
            .artifacts
            .values()
            .filter(|artifact| {
                state.selected_workspace_id.as_ref() == Some(&artifact.workspace_id)
                    && (state.selected_run_id.is_none()
                        || artifact.run_id.as_ref() == state.selected_run_id.as_ref())
            })
            .collect();
        artifacts.sort_by(|left, right| right.created_at.cmp(&left.created_at));
        let rows = artifacts
            .iter()
            .map(|artifact| {
                let interaction = state.artifact_states.get(&artifact.id);
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(artifact.name.clone()),
                        UiNode::badge(artifact.media_type.clone(), BadgeTone::Info),
                        UiNode::badge(format_size(artifact.size_bytes), BadgeTone::Neutral),
                        UiNode::badge(
                            if interaction.is_some_and(|item| item.dirty) {
                                "UNCOMMITTED"
                            } else {
                                "IMMUTABLE"
                            },
                            if interaction.is_some_and(|item| item.dirty) {
                                BadgeTone::Warning
                            } else {
                                BadgeTone::Success
                            },
                        ),
                    ]),
                    UiNode::text(format!(
                        "sha256:{} · created {}",
                        short_hash(&artifact.sha256),
                        artifact.created_at
                    )),
                    interaction.map_or_else(
                        || UiNode::text("No interactive state"),
                        |item| {
                            UiNode::text(format!(
                                "State revision {} · committed {} · {} interaction{}",
                                item.revision,
                                item.committed_revision,
                                item.interactions.len(),
                                if item.interactions.len() == 1 {
                                    ""
                                } else {
                                    "s"
                                }
                            ))
                        },
                    ),
                    UiNode::button(
                        format!("artifacts.open.{}", artifact.id),
                        "Open preview",
                        format!("artifacts.open:{}", artifact.id),
                    ),
                ])
                .with_id(format!("artifacts.row.{}", artifact.id))
            })
            .collect::<Vec<_>>();

        let notice = match state.resource_state(ResourceClass::Artifacts) {
            Some(ResourceState::Loading) => UiNode::badge("LOADING ARTIFACTS", BadgeTone::Info),
            Some(ResourceState::Unavailable { reason }) => UiNode::column(vec![
                UiNode::badge("ARTIFACTS UNAVAILABLE", BadgeTone::Warning),
                UiNode::text(reason.clone()),
            ]),
            Some(ResourceState::Failed { reason }) => UiNode::column(vec![
                UiNode::badge("ARTIFACT LOAD FAILED", BadgeTone::Danger),
                UiNode::text(reason.clone()),
            ]),
            Some(ResourceState::Stale { reason }) => UiNode::column(vec![
                UiNode::badge("ARTIFACTS STALE", BadgeTone::Warning),
                UiNode::text(reason.clone()),
            ]),
            Some(ResourceState::Ready) | None => {
                UiNode::badge("CONTENT-ADDRESSED STORAGE", BadgeTone::Success)
            }
        };
        let list = if rows.is_empty() {
            UiNode::column(vec![
                UiNode::text("No artifacts in the selected run"),
                UiNode::text(
                    "Artifacts created by agents appear here independently of transcript position.",
                ),
            ])
            .with_id("config.artifacts.empty")
        } else {
            UiNode::list("config.artifacts.list", "Artifact gallery", rows)
        };
        UiNode::column(vec![
            notice,
            UiNode::row(vec![
                UiNode::badge(format!("{} ITEMS", artifacts.len()), BadgeTone::Info),
                UiNode::badge(
                    format!(
                        "{} BYTES",
                        artifacts
                            .iter()
                            .map(|artifact| artifact.size_bytes)
                            .sum::<u64>()
                    ),
                    BadgeTone::Neutral,
                ),
            ]),
            list,
        ])
        .with_id("config.artifacts")
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let action = match event {
            UiEvent::Activated { action, .. }
            | UiEvent::ValueChanged { action, .. }
            | UiEvent::Submitted { action, .. }
            | UiEvent::SelectionChanged { action, .. } => action.as_str(),
            UiEvent::FocusChanged { .. } => return None,
        };
        action
            .strip_prefix("artifacts.open:")
            .map(|id| DesktopAction::OpenArtifact {
                artifact_id: ArtifactId::new(id),
            })
    }
}

fn short_hash(value: &str) -> &str {
    value.get(..12).unwrap_or(value)
}

fn format_size(bytes: u64) -> String {
    if bytes >= 1_048_576 {
        format!("{:.1} MiB", bytes as f64 / 1_048_576.0)
    } else if bytes >= 1_024 {
        format!("{:.1} KiB", bytes as f64 / 1_024.0)
    } else {
        format!("{bytes} B")
    }
}
