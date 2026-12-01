use std::collections::BTreeMap;
use std::sync::Arc;

use desktop_artifacts::{
    ArtifactId, ArtifactPreview, ArtifactRef, ArtifactRenderer, ArtifactRendererDescriptor,
    ArtifactRendererRegistry, HtmlSafeFallbackArtifactRenderer, MessageContent,
    MessageRenderContext, MessageRenderError, MessageRenderNode, MessageRenderer,
    MessageRendererDescriptor, MessageRendererRegistry, RenderedMessage, RendererId,
};
use serde_json::json;

fn artifact(media_type: &str) -> ArtifactRef {
    ArtifactRef {
        id: ArtifactId::new("artifact_test"),
        name: "capability.html".to_string(),
        media_type: media_type.to_string(),
        sha256: "0123456789abcdef".repeat(4),
        size_bytes: 128,
        metadata: BTreeMap::new(),
    }
}

struct ReplacementTextRenderer {
    descriptor: MessageRendererDescriptor,
}

impl ReplacementTextRenderer {
    fn new() -> Self {
        Self {
            descriptor: MessageRendererDescriptor {
                id: RendererId::new("message.text"),
                priority: 999,
                label: "Replacement text",
            },
        }
    }
}

impl MessageRenderer for ReplacementTextRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Text { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        Ok(RenderedMessage {
            renderer_id: self.descriptor.id.clone(),
            source_kind: content.kind_name().to_string(),
            node: MessageRenderNode::PlainText {
                text: "replacement".to_string(),
            },
            actions: Vec::new(),
            metadata: BTreeMap::new(),
        })
    }
}

#[test]
fn renderer_can_be_replaced_by_stable_id_without_registry_changes() {
    let mut registry = MessageRendererRegistry::with_safe_defaults();
    let replacement = Arc::new(ReplacementTextRenderer::new());
    assert!(registry.register(replacement).is_some());

    let rendered = registry
        .render(
            &MessageContent::Text {
                text: "original".to_string(),
            },
            &MessageRenderContext::default(),
        )
        .expect("replacement renderer should render");

    assert_eq!(rendered.renderer_id, RendererId::new("message.text"));
    assert_eq!(
        rendered.node,
        MessageRenderNode::PlainText {
            text: "replacement".to_string()
        }
    );
}

#[test]
fn unknown_content_remains_visible_and_preserves_raw_payload() {
    let registry = MessageRendererRegistry::with_safe_defaults();
    let raw = json!({"future": {"nested": [1, 2, 3]}, "kind": "new.card"});
    let rendered = registry
        .render(
            &MessageContent::Unknown {
                media_type: Some("application/vnd.future+json".to_string()),
                raw: raw.clone(),
            },
            &MessageRenderContext::default(),
        )
        .expect("fallback should always render");

    let MessageRenderNode::UnknownCard {
        media_type,
        raw: rendered_raw,
        explanation,
    } = rendered.node
    else {
        panic!("expected unknown fallback card");
    };
    assert_eq!(media_type.as_deref(), Some("application/vnd.future+json"));
    assert_eq!(rendered_raw, raw);
    assert!(explanation.contains("preserved"));
}

#[test]
fn safe_defaults_expose_every_required_message_renderer() {
    let ids: Vec<String> = MessageRendererRegistry::with_safe_defaults()
        .descriptors()
        .into_iter()
        .map(|descriptor| descriptor.id.0)
        .collect();

    for expected in [
        "message.text",
        "message.markdown",
        "message.code",
        "message.tool",
        "message.approval",
        "message.plan",
        "message.agent_event",
        "message.image",
        "message.file",
        "message.html_safe_fallback",
        "message.unknown",
    ] {
        assert!(ids.iter().any(|id| id == expected), "missing {expected}");
    }
}

struct ReplacementHtmlRenderer {
    descriptor: ArtifactRendererDescriptor,
}

impl ArtifactRenderer for ReplacementHtmlRenderer {
    fn descriptor(&self) -> &ArtifactRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, artifact: &ArtifactRef) -> bool {
        artifact.media_type.starts_with("text/html")
    }

    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        ArtifactPreview::Unavailable {
            artifact: artifact.clone(),
            explanation: "replacement".to_string(),
        }
    }

    fn isolated_open_request(
        &self,
        _artifact: &ArtifactRef,
    ) -> Option<desktop_artifacts::IsolatedArtifactOpenRequest> {
        None
    }
}

#[test]
fn artifact_renderer_is_replaceable_by_stable_id() {
    let mut registry = ArtifactRendererRegistry::with_safe_defaults();
    assert!(
        registry
            .register(Arc::new(ReplacementHtmlRenderer {
                descriptor: ArtifactRendererDescriptor {
                    id: "artifact.html_safe_fallback".to_string(),
                    label: "Replacement HTML",
                    priority: 1_000,
                },
            }))
            .is_some()
    );

    let preview = registry.preview(&artifact("text/html"));
    assert!(matches!(
        preview,
        ArtifactPreview::Unavailable { explanation, .. } if explanation == "replacement"
    ));
}

#[test]
fn concrete_html_renderer_can_still_be_registered_independently() {
    let mut registry = ArtifactRendererRegistry::new();
    registry.register(Arc::new(HtmlSafeFallbackArtifactRenderer::default()));
    assert!(matches!(
        registry.preview(&artifact("text/html; charset=utf-8")),
        ArtifactPreview::InertHtml { .. }
    ));
}
