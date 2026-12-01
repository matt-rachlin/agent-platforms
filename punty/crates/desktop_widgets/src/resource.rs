use std::sync::Arc;

use desktop_components::{BadgeTone, ScrollAxis, UiLength, UiNode, UiNodeKind};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{DesktopAction, DesktopReadModel, OpenResource, ResourceContent};

use crate::common::{TypedWidgetFactory, WidgetBehavior, event_parts};

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<ResourceViewer>::new(
        WidgetDescriptor {
            id: WidgetId::from("resource-viewer"),
            title: "Resource viewer",
            icon: desktop_theme::icon_ids::FILE,
            default_region: DockRegion::Right,
            min_size: LogicalSize {
                width: 260.0,
                height: 180.0,
            },
            preferred_size: LogicalSize {
                width: 440.0,
                height: 360.0,
            },
            singleton: true,
            capabilities: &[
                WidgetCapability::Selection,
                WidgetCapability::Commands,
                WidgetCapability::Resize,
            ],
        },
    ))
}

#[derive(Default)]
struct ResourceViewer;

impl WidgetBehavior for ResourceViewer {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        let (subtitle, body) = match (&state.open_resource, &state.resource_content) {
            (None, _) => (
                Some("Files and artifacts open here".to_owned()),
                vec![UiNode::text(
                    "Choose Open beside a workspace file or transcript artifact.",
                )],
            ),
            (
                Some(OpenResource::File { workspace_id, path }),
                Some(ResourceContent::File {
                    workspace_id: loaded_workspace,
                    path: loaded_path,
                    content,
                    truncated,
                }),
            ) if workspace_id == loaded_workspace && path == loaded_path => (
                Some(path.clone()),
                resource_body(
                    vec![
                        UiNode::badge("WORKSPACE FILE", BadgeTone::Info),
                        UiNode::badge(
                            if *truncated { "TRUNCATED" } else { "COMPLETE" },
                            if *truncated {
                                BadgeTone::Warning
                            } else {
                                BadgeTone::Success
                            },
                        ),
                    ],
                    content.clone(),
                ),
            ),
            (
                Some(OpenResource::Artifact(artifact_id)),
                Some(ResourceContent::Artifact {
                    artifact_id: loaded_artifact,
                    name,
                    media_type,
                    preview_text,
                    size_bytes,
                    truncated,
                }),
            ) if artifact_id == loaded_artifact => {
                let mut badges = vec![
                    UiNode::badge(media_type.clone(), BadgeTone::Info),
                    UiNode::badge(format!("{size_bytes} B"), BadgeTone::Neutral),
                ];
                if *truncated {
                    badges.push(UiNode::badge("TRUNCATED", BadgeTone::Warning));
                }
                if media_type.contains("html") {
                    badges.push(UiNode::badge("INERT SOURCE", BadgeTone::Warning));
                }
                let preview = preview_text.clone().unwrap_or_else(|| {
                    "Binary artifact metadata loaded. The native process does not interpret this media type."
                        .to_owned()
                });
                (Some(name.clone()), resource_body(badges, preview))
            }
            (Some(OpenResource::File { path, .. }), _) => (
                Some(path.clone()),
                vec![UiNode::badge("LOADING FILE", BadgeTone::Info)],
            ),
            (Some(OpenResource::Artifact(artifact_id)), _) => (
                Some(artifact_id.to_string()),
                vec![UiNode::badge("LOADING ARTIFACT", BadgeTone::Info)],
            ),
        };
        let mut panel = UiNode::panel("widget.resource", "Resource viewer", subtitle, body);
        if let UiNodeKind::Panel { header_actions, .. } = &mut panel.kind {
            header_actions.push(UiNode::button("resource.close", "Close", "resource.close"));
        }
        panel
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, _) = event_parts(instance, event)?;
        (action == "resource.close").then_some(DesktopAction::CloseResource)
    }
}

fn resource_body(badges: Vec<UiNode>, content: String) -> Vec<UiNode> {
    let mut source = UiNode::text(content).with_id("resource.content");
    source.style.width = UiLength::Fill;
    source.style.min_width = Some(0);
    vec![
        UiNode::row(badges),
        UiNode::scroll_manual(ScrollAxis::Both, source).with_id("resource.scroll"),
    ]
}
