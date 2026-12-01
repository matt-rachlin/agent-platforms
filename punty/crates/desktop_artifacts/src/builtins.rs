use std::collections::BTreeMap;
use std::sync::Arc;

use crate::{
    AccessPolicy, ApprovalCardState, ArtifactHostPolicy, ArtifactOpenDisposition, ArtifactPreview,
    ArtifactRef, ArtifactRenderer, ArtifactRendererDescriptor, ArtifactRendererRegistry,
    HostBridgePolicy, IsolatedArtifactOpenRequest, MessageContent, MessageRenderContext,
    MessageRenderError, MessageRenderNode, MessageRenderer, MessageRendererDescriptor,
    MessageRendererRegistry, RenderAction, RenderedMessage, RendererId, ScriptPolicy,
};

const NORMAL_PRIORITY: i32 = 100;
const ARTIFACT_FALLBACK_PRIORITY: i32 = -1_000;
const UNKNOWN_PRIORITY: i32 = i32::MIN;

fn message_descriptor(id: &str, label: &'static str, priority: i32) -> MessageRendererDescriptor {
    MessageRendererDescriptor {
        id: RendererId::new(id),
        priority,
        label,
    }
}

fn rendered(
    descriptor: &MessageRendererDescriptor,
    content: &MessageContent,
    node: MessageRenderNode,
    actions: Vec<RenderAction>,
) -> RenderedMessage {
    RenderedMessage {
        renderer_id: descriptor.id.clone(),
        source_kind: content.kind_name().to_string(),
        node,
        actions,
        metadata: BTreeMap::new(),
    }
}

fn action(id: &str, label: &str, enabled: bool, requires_confirmation: bool) -> RenderAction {
    RenderAction {
        id: id.to_string(),
        label: label.to_string(),
        enabled,
        requires_confirmation,
    }
}

pub struct TextMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for TextMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.text", "Plain text", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for TextMessageRenderer {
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
        let MessageContent::Text { text } = content else {
            return Err(failed(&self.descriptor, "expected text content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::PlainText { text: text.clone() },
            vec![action("copy", "Copy", true, false)],
        ))
    }
}

pub struct MarkdownMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for MarkdownMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.markdown", "Markdown", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for MarkdownMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Markdown { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::Markdown { source } = content else {
            return Err(failed(&self.descriptor, "expected Markdown content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::MarkdownDocument {
                source: source.clone(),
                allow_raw_html: false,
            },
            vec![
                action("copy", "Copy", true, false),
                action("copy_source", "Copy source", true, false),
            ],
        ))
    }
}

pub struct CodeMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for CodeMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.code", "Code", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for CodeMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Code { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::Code {
            language,
            code,
            filename,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected code content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::CodeBlock {
                language: language.clone(),
                code: code.clone(),
                filename: filename.clone(),
            },
            vec![action("copy", "Copy code", true, false)],
        ))
    }
}

pub struct ToolMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for ToolMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.tool", "Tool request/result", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for ToolMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Tool { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::Tool {
            tool_name,
            invocation_id,
            state,
            summary,
            detail,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected tool content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::ToolCard {
                tool_name: tool_name.clone(),
                invocation_id: invocation_id.clone(),
                state: state.clone(),
                summary: summary.clone(),
                detail: detail.clone(),
            },
            vec![
                action("copy", "Copy result", true, false),
                action(
                    "open_runtime",
                    "Open runtime",
                    invocation_id.is_some(),
                    false,
                ),
            ],
        ))
    }
}

pub struct ApprovalMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for ApprovalMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.approval", "Approval", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for ApprovalMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Approval { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::Approval {
            approval_id,
            title,
            summary,
            state,
            requested_scope,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected approval content"));
        };
        let pending = state == &ApprovalCardState::Pending;
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::ApprovalCard {
                approval_id: approval_id.clone(),
                title: title.clone(),
                summary: summary.clone(),
                state: state.clone(),
                requested_scope: requested_scope.clone(),
            },
            vec![
                action("approve", "Approve", pending, true),
                action("deny", "Deny", pending, true),
                action("inspect", "Inspect", true, false),
            ],
        ))
    }
}

pub struct PlanMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for PlanMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.plan", "Plan/task update", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for PlanMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Plan { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::Plan {
            title,
            summary,
            tasks,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected plan content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::PlanCard {
                title: title.clone(),
                summary: summary.clone(),
                tasks: tasks.clone(),
            },
            vec![action("open_tasks", "Open task list", true, false)],
        ))
    }
}

pub struct AgentEventMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for AgentEventMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor(
                "message.agent_event",
                "Agent/team event",
                NORMAL_PRIORITY,
            ),
        }
    }
}

impl MessageRenderer for AgentEventMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::AgentEvent { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::AgentEvent {
            event_kind,
            agent_id,
            agent_name,
            state,
            summary,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected agent event content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::AgentEventCard {
                event_kind: event_kind.clone(),
                agent_id: agent_id.clone(),
                agent_name: agent_name.clone(),
                state: state.clone(),
                summary: summary.clone(),
            },
            vec![action(
                "inspect_agent",
                "Inspect agent",
                agent_id.is_some(),
                false,
            )],
        ))
    }
}

pub struct ImageMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for ImageMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.image", "Image/media", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for ImageMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::Image { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::Image {
            artifact,
            alt,
            width,
            height,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected image content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::ImageCard {
                artifact: artifact.clone(),
                alt: alt.clone(),
                width: *width,
                height: *height,
            },
            vec![
                action("open_artifact", "Open", true, false),
                action("download_artifact", "Download", true, false),
            ],
        ))
    }
}

pub struct FileMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for FileMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.file", "File attachment", NORMAL_PRIORITY),
        }
    }
}

impl MessageRenderer for FileMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::File { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::File {
            artifact,
            display_name,
        } = content
        else {
            return Err(failed(&self.descriptor, "expected file content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::FileCard {
                artifact: artifact.clone(),
                display_name: display_name.clone(),
            },
            vec![
                action("open_artifact", "Open", true, false),
                action("download_artifact", "Download", true, false),
            ],
        ))
    }
}

pub struct HtmlSafeFallbackMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for HtmlSafeFallbackMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor(
                "message.html_safe_fallback",
                "Safe HTML artifact fallback",
                NORMAL_PRIORITY,
            ),
        }
    }
}

impl MessageRenderer for HtmlSafeFallbackMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, content: &MessageContent) -> bool {
        matches!(content, MessageContent::HtmlArtifact { .. })
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let MessageContent::HtmlArtifact { artifact, title } = content else {
            return Err(failed(&self.descriptor, "expected HTML artifact content"));
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::ArtifactCard {
                title: title.clone(),
                preview: ArtifactPreview::InertHtml {
                    artifact: artifact.clone(),
                    explanation: "HTML is untrusted and is not executed inline.".to_string(),
                    isolated_open_available: true,
                },
            },
            vec![
                action("open_isolated", "Open isolated preview", true, true),
                action("download_artifact", "Download source", true, false),
            ],
        ))
    }
}

pub struct UnknownMessageRenderer {
    descriptor: MessageRendererDescriptor,
}

impl Default for UnknownMessageRenderer {
    fn default() -> Self {
        Self {
            descriptor: message_descriptor("message.unknown", "Unknown/fallback", UNKNOWN_PRIORITY),
        }
    }
}

impl MessageRenderer for UnknownMessageRenderer {
    fn descriptor(&self) -> &MessageRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, _content: &MessageContent) -> bool {
        true
    }

    fn render(
        &self,
        content: &MessageContent,
        _context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let (media_type, raw) = match content {
            MessageContent::Unknown { media_type, raw } => (media_type.clone(), raw.clone()),
            _ => (
                Some(format!(
                    "application/vnd.punty.{}+json",
                    content.kind_name()
                )),
                serde_json::to_value(content).unwrap_or(serde_json::Value::Null),
            ),
        };
        Ok(rendered(
            &self.descriptor,
            content,
            MessageRenderNode::UnknownCard {
                media_type,
                raw,
                explanation: "No specialized renderer is registered; raw content is preserved."
                    .to_string(),
            },
            vec![action("copy_raw", "Copy raw content", true, false)],
        ))
    }
}

fn failed(descriptor: &MessageRendererDescriptor, message: &str) -> MessageRenderError {
    MessageRenderError::RendererFailed {
        renderer_id: descriptor.id.clone(),
        message: message.to_string(),
    }
}

impl MessageRendererRegistry {
    pub fn with_safe_defaults() -> Self {
        let mut registry = Self::new();
        registry.register(Arc::new(TextMessageRenderer::default()));
        registry.register(Arc::new(MarkdownMessageRenderer::default()));
        registry.register(Arc::new(CodeMessageRenderer::default()));
        registry.register(Arc::new(ToolMessageRenderer::default()));
        registry.register(Arc::new(ApprovalMessageRenderer::default()));
        registry.register(Arc::new(PlanMessageRenderer::default()));
        registry.register(Arc::new(AgentEventMessageRenderer::default()));
        registry.register(Arc::new(ImageMessageRenderer::default()));
        registry.register(Arc::new(FileMessageRenderer::default()));
        registry.register(Arc::new(HtmlSafeFallbackMessageRenderer::default()));
        registry.register(Arc::new(UnknownMessageRenderer::default()));
        registry
    }
}

pub struct TextArtifactRenderer {
    descriptor: ArtifactRendererDescriptor,
}

impl Default for TextArtifactRenderer {
    fn default() -> Self {
        Self {
            descriptor: artifact_descriptor("artifact.text", "Text artifact", NORMAL_PRIORITY),
        }
    }
}

impl ArtifactRenderer for TextArtifactRenderer {
    fn descriptor(&self) -> &ArtifactRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, artifact: &ArtifactRef) -> bool {
        normalized_media_type(artifact).starts_with("text/")
            && !is_html_media_type(artifact)
            && normalized_media_type(artifact) != "text/markdown"
    }

    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        ArtifactPreview::Text {
            artifact: artifact.clone(),
            literal_only: true,
        }
    }

    fn isolated_open_request(
        &self,
        _artifact: &ArtifactRef,
    ) -> Option<IsolatedArtifactOpenRequest> {
        None
    }
}

pub struct CodeArtifactRenderer {
    descriptor: ArtifactRendererDescriptor,
}

impl Default for CodeArtifactRenderer {
    fn default() -> Self {
        Self {
            descriptor: artifact_descriptor("artifact.code", "Code artifact", NORMAL_PRIORITY + 10),
        }
    }
}

impl ArtifactRenderer for CodeArtifactRenderer {
    fn descriptor(&self) -> &ArtifactRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, artifact: &ArtifactRef) -> bool {
        let media_type = normalized_media_type(artifact);
        media_type == "text/markdown"
            || media_type == "application/json"
            || media_type.ends_with("+json")
            || artifact.metadata.contains_key("language")
    }

    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        ArtifactPreview::Code {
            artifact: artifact.clone(),
            language: artifact
                .metadata
                .get("language")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string),
            literal_only: true,
        }
    }

    fn isolated_open_request(
        &self,
        _artifact: &ArtifactRef,
    ) -> Option<IsolatedArtifactOpenRequest> {
        None
    }
}

pub struct ImageArtifactRenderer {
    descriptor: ArtifactRendererDescriptor,
}

impl Default for ImageArtifactRenderer {
    fn default() -> Self {
        Self {
            descriptor: artifact_descriptor("artifact.image", "Image artifact", NORMAL_PRIORITY),
        }
    }
}

impl ArtifactRenderer for ImageArtifactRenderer {
    fn descriptor(&self) -> &ArtifactRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, artifact: &ArtifactRef) -> bool {
        normalized_media_type(artifact).starts_with("image/")
    }

    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        ArtifactPreview::Image {
            artifact: artifact.clone(),
            alt: artifact
                .metadata
                .get("alt")
                .and_then(serde_json::Value::as_str)
                .unwrap_or(&artifact.name)
                .to_string(),
        }
    }

    fn isolated_open_request(
        &self,
        _artifact: &ArtifactRef,
    ) -> Option<IsolatedArtifactOpenRequest> {
        None
    }
}

pub struct HtmlSafeFallbackArtifactRenderer {
    descriptor: ArtifactRendererDescriptor,
}

impl Default for HtmlSafeFallbackArtifactRenderer {
    fn default() -> Self {
        Self {
            descriptor: artifact_descriptor(
                "artifact.html_safe_fallback",
                "Safe HTML fallback",
                NORMAL_PRIORITY + 20,
            ),
        }
    }
}

impl ArtifactRenderer for HtmlSafeFallbackArtifactRenderer {
    fn descriptor(&self) -> &ArtifactRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, artifact: &ArtifactRef) -> bool {
        is_html_media_type(artifact)
    }

    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        ArtifactPreview::InertHtml {
            artifact: artifact.clone(),
            explanation: "HTML is untrusted and is not executed inline.".to_string(),
            isolated_open_available: true,
        }
    }

    fn isolated_open_request(&self, artifact: &ArtifactRef) -> Option<IsolatedArtifactOpenRequest> {
        let policy = ArtifactHostPolicy::inert_html_default();
        debug_assert!(policy.validate_inert_html().is_ok());
        Some(IsolatedArtifactOpenRequest {
            artifact: artifact.clone(),
            renderer_id: self.descriptor.id.clone(),
            opaque_origin_key: format!("artifact-revision:{}", artifact.sha256),
            policy,
        })
    }
}

pub struct FileArtifactRenderer {
    descriptor: ArtifactRendererDescriptor,
}

impl Default for FileArtifactRenderer {
    fn default() -> Self {
        Self {
            descriptor: artifact_descriptor(
                "artifact.file_fallback",
                "File artifact fallback",
                ARTIFACT_FALLBACK_PRIORITY,
            ),
        }
    }
}

impl ArtifactRenderer for FileArtifactRenderer {
    fn descriptor(&self) -> &ArtifactRendererDescriptor {
        &self.descriptor
    }

    fn supports(&self, _artifact: &ArtifactRef) -> bool {
        true
    }

    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        ArtifactPreview::File {
            artifact: artifact.clone(),
        }
    }

    fn isolated_open_request(&self, artifact: &ArtifactRef) -> Option<IsolatedArtifactOpenRequest> {
        Some(IsolatedArtifactOpenRequest {
            artifact: artifact.clone(),
            renderer_id: self.descriptor.id.clone(),
            opaque_origin_key: format!("artifact-revision:{}", artifact.sha256),
            policy: ArtifactHostPolicy {
                inline_allowed: false,
                disposition: ArtifactOpenDisposition::ExplicitExternalApplication,
                network: AccessPolicy::Deny,
                filesystem: AccessPolicy::Deny,
                scripts: ScriptPolicy::Disabled,
                host_bridge: HostBridgePolicy::Disabled,
                persistent_storage: false,
                external_navigation_requires_confirmation: true,
                max_bytes: 100_000_000,
                load_timeout_ms: 10_000,
            },
        })
    }
}

impl ArtifactRendererRegistry {
    pub fn with_safe_defaults() -> Self {
        let mut registry = Self::new();
        registry.register(Arc::new(TextArtifactRenderer::default()));
        registry.register(Arc::new(CodeArtifactRenderer::default()));
        registry.register(Arc::new(ImageArtifactRenderer::default()));
        registry.register(Arc::new(HtmlSafeFallbackArtifactRenderer::default()));
        registry.register(Arc::new(FileArtifactRenderer::default()));
        registry
    }
}

fn artifact_descriptor(id: &str, label: &'static str, priority: i32) -> ArtifactRendererDescriptor {
    ArtifactRendererDescriptor {
        id: id.to_string(),
        label,
        priority,
    }
}

fn normalized_media_type(artifact: &ArtifactRef) -> String {
    artifact
        .media_type
        .split(';')
        .next()
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase()
}

fn is_html_media_type(artifact: &ArtifactRef) -> bool {
    matches!(
        normalized_media_type(artifact).as_str(),
        "text/html" | "application/xhtml+xml"
    )
}
