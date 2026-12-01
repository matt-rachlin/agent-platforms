use std::cmp::Reverse;
use std::collections::BTreeMap;
use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

use crate::{ArtifactPreview, ArtifactRef};

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(transparent)]
pub struct RendererId(pub String);

impl RendererId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ToolCallState {
    Requested,
    Running,
    WaitingApproval,
    Completed,
    Failed,
    Cancelled,
    Unknown(String),
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalCardState {
    Pending,
    Approved,
    Denied,
    Expired,
    Unknown(String),
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct PlanTaskContent {
    pub id: Option<String>,
    pub title: String,
    pub state: String,
    pub assignee: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum MessageContent {
    Text {
        text: String,
    },
    Markdown {
        source: String,
    },
    Code {
        language: Option<String>,
        code: String,
        filename: Option<String>,
    },
    Tool {
        tool_name: String,
        invocation_id: Option<String>,
        state: ToolCallState,
        summary: String,
        detail: Option<String>,
    },
    Approval {
        approval_id: String,
        title: String,
        summary: String,
        state: ApprovalCardState,
        requested_scope: Option<String>,
    },
    Plan {
        title: String,
        summary: Option<String>,
        tasks: Vec<PlanTaskContent>,
    },
    AgentEvent {
        event_kind: String,
        agent_id: Option<String>,
        agent_name: Option<String>,
        state: Option<String>,
        summary: String,
    },
    Image {
        artifact: ArtifactRef,
        alt: String,
        width: Option<u32>,
        height: Option<u32>,
    },
    File {
        artifact: ArtifactRef,
        display_name: String,
    },
    HtmlArtifact {
        artifact: ArtifactRef,
        title: String,
    },
    Unknown {
        media_type: Option<String>,
        raw: Value,
    },
}

impl MessageContent {
    pub fn kind_name(&self) -> &'static str {
        match self {
            Self::Text { .. } => "text",
            Self::Markdown { .. } => "markdown",
            Self::Code { .. } => "code",
            Self::Tool { .. } => "tool",
            Self::Approval { .. } => "approval",
            Self::Plan { .. } => "plan",
            Self::AgentEvent { .. } => "agent_event",
            Self::Image { .. } => "image",
            Self::File { .. } => "file",
            Self::HtmlArtifact { .. } => "html_artifact",
            Self::Unknown { .. } => "unknown",
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct RenderAction {
    pub id: String,
    pub label: String,
    pub enabled: bool,
    pub requires_confirmation: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum MessageRenderNode {
    PlainText {
        text: String,
    },
    MarkdownDocument {
        source: String,
        /// Always false for the built-in renderer. A UI adapter must not reinterpret it.
        allow_raw_html: bool,
    },
    CodeBlock {
        language: Option<String>,
        code: String,
        filename: Option<String>,
    },
    ToolCard {
        tool_name: String,
        invocation_id: Option<String>,
        state: ToolCallState,
        summary: String,
        detail: Option<String>,
    },
    ApprovalCard {
        approval_id: String,
        title: String,
        summary: String,
        state: ApprovalCardState,
        requested_scope: Option<String>,
    },
    PlanCard {
        title: String,
        summary: Option<String>,
        tasks: Vec<PlanTaskContent>,
    },
    AgentEventCard {
        event_kind: String,
        agent_id: Option<String>,
        agent_name: Option<String>,
        state: Option<String>,
        summary: String,
    },
    ImageCard {
        artifact: ArtifactRef,
        alt: String,
        width: Option<u32>,
        height: Option<u32>,
    },
    FileCard {
        artifact: ArtifactRef,
        display_name: String,
    },
    ArtifactCard {
        title: String,
        preview: ArtifactPreview,
    },
    UnknownCard {
        media_type: Option<String>,
        raw: Value,
        explanation: String,
    },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RenderedMessage {
    pub renderer_id: RendererId,
    pub source_kind: String,
    pub node: MessageRenderNode,
    pub actions: Vec<RenderAction>,
    #[serde(default)]
    pub metadata: BTreeMap<String, Value>,
}

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct MessageRenderContext {
    pub selected: bool,
    pub compact: bool,
    pub reduced_motion: bool,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct MessageRendererDescriptor {
    pub id: RendererId,
    pub priority: i32,
    pub label: &'static str,
}

#[derive(Debug, Error, Eq, PartialEq)]
pub enum MessageRenderError {
    #[error("no message renderer accepted content kind {0}")]
    Unsupported(String),
    #[error("renderer {renderer_id:?} failed: {message}")]
    RendererFailed {
        renderer_id: RendererId,
        message: String,
    },
}

pub trait MessageRenderer: Send + Sync {
    fn descriptor(&self) -> &MessageRendererDescriptor;
    fn supports(&self, content: &MessageContent) -> bool;
    fn render(
        &self,
        content: &MessageContent,
        context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError>;
}

#[derive(Default)]
pub struct MessageRendererRegistry {
    renderers: Vec<Arc<dyn MessageRenderer>>,
}

impl MessageRendererRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    /// Registers or replaces a renderer with the same stable ID.
    pub fn register(
        &mut self,
        renderer: Arc<dyn MessageRenderer>,
    ) -> Option<Arc<dyn MessageRenderer>> {
        let id = &renderer.descriptor().id;
        let replaced = self
            .renderers
            .iter()
            .position(|candidate| &candidate.descriptor().id == id)
            .map(|index| self.renderers.remove(index));
        self.renderers.push(renderer);
        self.renderers.sort_by_key(|candidate| {
            (
                Reverse(candidate.descriptor().priority),
                candidate.descriptor().id.clone(),
            )
        });
        replaced
    }

    pub fn remove(&mut self, id: &RendererId) -> Option<Arc<dyn MessageRenderer>> {
        let index = self
            .renderers
            .iter()
            .position(|candidate| &candidate.descriptor().id == id)?;
        Some(self.renderers.remove(index))
    }

    pub fn descriptors(&self) -> Vec<MessageRendererDescriptor> {
        self.renderers
            .iter()
            .map(|renderer| renderer.descriptor().clone())
            .collect()
    }

    pub fn render(
        &self,
        content: &MessageContent,
        context: &MessageRenderContext,
    ) -> Result<RenderedMessage, MessageRenderError> {
        let renderer = self
            .renderers
            .iter()
            .find(|renderer| renderer.supports(content))
            .ok_or_else(|| MessageRenderError::Unsupported(content.kind_name().to_string()))?;
        renderer.render(content, context)
    }
}
