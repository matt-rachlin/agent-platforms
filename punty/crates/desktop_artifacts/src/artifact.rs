use std::cmp::Reverse;
use std::collections::BTreeMap;
use std::sync::Arc;

use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(transparent)]
pub struct ArtifactId(pub String);

impl ArtifactId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct ArtifactRef {
    pub id: ArtifactId,
    pub name: String,
    pub media_type: String,
    pub sha256: String,
    pub size_bytes: u64,
    #[serde(default)]
    pub metadata: BTreeMap<String, Value>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ArtifactRendererDescriptor {
    pub id: String,
    pub label: &'static str,
    pub priority: i32,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactPreview {
    Text {
        artifact: ArtifactRef,
        literal_only: bool,
    },
    Code {
        artifact: ArtifactRef,
        language: Option<String>,
        literal_only: bool,
    },
    Image {
        artifact: ArtifactRef,
        alt: String,
    },
    File {
        artifact: ArtifactRef,
    },
    /// An intentionally non-executable preview. It contains metadata, never HTML bytes.
    InertHtml {
        artifact: ArtifactRef,
        explanation: String,
        isolated_open_available: bool,
    },
    Unavailable {
        artifact: ArtifactRef,
        explanation: String,
    },
}

impl ArtifactPreview {
    pub fn artifact(&self) -> &ArtifactRef {
        match self {
            Self::Text { artifact, .. }
            | Self::Code { artifact, .. }
            | Self::Image { artifact, .. }
            | Self::File { artifact }
            | Self::InertHtml { artifact, .. }
            | Self::Unavailable { artifact, .. } => artifact,
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ArtifactOpenDisposition {
    ExplicitIsolatedTopLevel,
    ExplicitExternalApplication,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AccessPolicy {
    Deny,
    ExplicitAllowlist,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScriptPolicy {
    Disabled,
    IsolatedBridgeOnly,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum HostBridgePolicy {
    Disabled,
    VersionedArtifactStateOnly,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct ArtifactHostPolicy {
    pub inline_allowed: bool,
    pub disposition: ArtifactOpenDisposition,
    pub network: AccessPolicy,
    pub filesystem: AccessPolicy,
    pub scripts: ScriptPolicy,
    pub host_bridge: HostBridgePolicy,
    pub persistent_storage: bool,
    pub external_navigation_requires_confirmation: bool,
    pub max_bytes: u64,
    pub load_timeout_ms: u64,
}

impl ArtifactHostPolicy {
    pub const fn inert_html_default() -> Self {
        Self {
            inline_allowed: false,
            disposition: ArtifactOpenDisposition::ExplicitIsolatedTopLevel,
            network: AccessPolicy::Deny,
            filesystem: AccessPolicy::Deny,
            scripts: ScriptPolicy::Disabled,
            host_bridge: HostBridgePolicy::Disabled,
            persistent_storage: false,
            external_navigation_requires_confirmation: true,
            max_bytes: 2_000_000,
            load_timeout_ms: 10_000,
        }
    }

    pub fn validate_inert_html(&self) -> Result<(), ArtifactPolicyError> {
        if self.inline_allowed {
            return Err(ArtifactPolicyError::InlineHtmlForbidden);
        }
        if self.network != AccessPolicy::Deny || self.filesystem != AccessPolicy::Deny {
            return Err(ArtifactPolicyError::AmbientAccessForbidden);
        }
        if self.scripts != ScriptPolicy::Disabled || self.host_bridge != HostBridgePolicy::Disabled
        {
            return Err(ArtifactPolicyError::ExecutableHtmlForbidden);
        }
        if self.persistent_storage {
            return Err(ArtifactPolicyError::PersistentStorageForbidden);
        }
        if !self.external_navigation_requires_confirmation {
            return Err(ArtifactPolicyError::NavigationConfirmationRequired);
        }
        if self.max_bytes == 0 || self.load_timeout_ms == 0 {
            return Err(ArtifactPolicyError::UnboundedResource);
        }
        Ok(())
    }
}

#[derive(Debug, Error, Eq, PartialEq)]
pub enum ArtifactPolicyError {
    #[error("HTML artifacts cannot render inline in the GPUI process")]
    InlineHtmlForbidden,
    #[error("inert HTML cannot have ambient network or filesystem access")]
    AmbientAccessForbidden,
    #[error("inert HTML cannot execute scripts or use a host bridge")]
    ExecutableHtmlForbidden,
    #[error("inert HTML cannot use persistent browser storage")]
    PersistentStorageForbidden,
    #[error("external navigation must require explicit operator confirmation")]
    NavigationConfirmationRequired,
    #[error("artifact byte and time bounds must be positive")]
    UnboundedResource,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct IsolatedArtifactOpenRequest {
    pub artifact: ArtifactRef,
    pub renderer_id: String,
    pub opaque_origin_key: String,
    pub policy: ArtifactHostPolicy,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct BoundedArtifactBytes {
    pub artifact: ArtifactRef,
    pub bytes: Vec<u8>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ArtifactInteractionState {
    pub artifact_id: ArtifactId,
    pub revision: u64,
    pub committed_revision: u64,
    pub state: Value,
    #[serde(default)]
    pub interactions: Vec<Value>,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PatchOperationKind {
    Add,
    Replace,
    Remove,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ArtifactPatchOperation {
    pub op: PatchOperationKind,
    pub path: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub value: Option<Value>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ArtifactInteractionCommand {
    pub artifact_id: ArtifactId,
    pub base_revision: u64,
    pub operations: Vec<ArtifactPatchOperation>,
}

impl ArtifactInteractionCommand {
    pub const MAX_OPERATIONS: usize = 64;
    pub const MAX_SERIALIZED_BYTES: usize = 64 * 1024;

    pub fn validate(&self) -> Result<(), ArtifactInteractionError> {
        if self.operations.is_empty() || self.operations.len() > Self::MAX_OPERATIONS {
            return Err(ArtifactInteractionError::InvalidOperationCount);
        }
        for operation in &self.operations {
            if !operation.path.starts_with('/') || operation.path.len() > 1024 {
                return Err(ArtifactInteractionError::InvalidPath);
            }
            if operation.op == PatchOperationKind::Remove && operation.value.is_some() {
                return Err(ArtifactInteractionError::UnexpectedRemoveValue);
            }
            if operation.op != PatchOperationKind::Remove && operation.value.is_none() {
                return Err(ArtifactInteractionError::MissingValue);
            }
        }
        let size = serde_json::to_vec(self)
            .map_err(|_| ArtifactInteractionError::InvalidPayload)?
            .len();
        if size > Self::MAX_SERIALIZED_BYTES {
            return Err(ArtifactInteractionError::PayloadTooLarge);
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct CommitArtifactInteraction {
    pub artifact_id: ArtifactId,
    pub revision: u64,
    pub addressed_agent_id: Option<String>,
    pub message: Option<String>,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct ArtifactCommandReceipt {
    pub accepted: bool,
    pub revision: u64,
}

#[derive(Debug, Error, Eq, PartialEq)]
pub enum ArtifactInteractionError {
    #[error("artifact patch must contain between 1 and 64 operations")]
    InvalidOperationCount,
    #[error("artifact patch path must be a bounded JSON pointer")]
    InvalidPath,
    #[error("remove operations cannot carry a value")]
    UnexpectedRemoveValue,
    #[error("add/replace operations require a value")]
    MissingValue,
    #[error("artifact patch is not serializable")]
    InvalidPayload,
    #[error("artifact patch exceeds 64 KiB")]
    PayloadTooLarge,
}

#[derive(Debug, Error, Eq, PartialEq)]
pub enum ArtifactHostError {
    #[error("artifact not found")]
    NotFound,
    #[error("artifact renderer is unavailable: {0}")]
    RendererUnavailable(String),
    #[error("artifact policy denied the operation: {0}")]
    PolicyDenied(String),
    #[error("artifact state conflict; current revision is {current_revision}")]
    RevisionConflict { current_revision: u64 },
    #[error("artifact transport failed: {0}")]
    Transport(String),
}

#[async_trait]
pub trait ArtifactHost: Send + Sync {
    async fn fetch(
        &self,
        artifact: &ArtifactRef,
    ) -> Result<BoundedArtifactBytes, ArtifactHostError>;

    async fn read_interaction_state(
        &self,
        artifact_id: &ArtifactId,
    ) -> Result<ArtifactInteractionState, ArtifactHostError>;

    async fn propose_interaction(
        &self,
        command: ArtifactInteractionCommand,
    ) -> Result<ArtifactInteractionState, ArtifactHostError>;

    async fn commit_interaction(
        &self,
        command: CommitArtifactInteraction,
    ) -> Result<ArtifactCommandReceipt, ArtifactHostError>;

    async fn open_isolated(
        &self,
        request: IsolatedArtifactOpenRequest,
    ) -> Result<(), ArtifactHostError>;
}

pub trait ArtifactRenderer: Send + Sync {
    fn descriptor(&self) -> &ArtifactRendererDescriptor;
    fn supports(&self, artifact: &ArtifactRef) -> bool;
    fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview;
    fn isolated_open_request(&self, artifact: &ArtifactRef) -> Option<IsolatedArtifactOpenRequest>;
}

#[derive(Default)]
pub struct ArtifactRendererRegistry {
    renderers: Vec<Arc<dyn ArtifactRenderer>>,
}

impl ArtifactRendererRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn register(
        &mut self,
        renderer: Arc<dyn ArtifactRenderer>,
    ) -> Option<Arc<dyn ArtifactRenderer>> {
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

    pub fn renderer_for(&self, artifact: &ArtifactRef) -> Option<&dyn ArtifactRenderer> {
        self.renderers
            .iter()
            .find(|renderer| renderer.supports(artifact))
            .map(AsRef::as_ref)
    }

    pub fn preview(&self, artifact: &ArtifactRef) -> ArtifactPreview {
        self.renderer_for(artifact).map_or_else(
            || ArtifactPreview::Unavailable {
                artifact: artifact.clone(),
                explanation: "No registered renderer supports this media type.".to_string(),
            },
            |renderer| renderer.preview(artifact),
        )
    }

    pub fn isolated_open_request(
        &self,
        artifact: &ArtifactRef,
    ) -> Option<IsolatedArtifactOpenRequest> {
        self.renderer_for(artifact)
            .and_then(|renderer| renderer.isolated_open_request(artifact))
    }

    pub fn descriptors(&self) -> Vec<ArtifactRendererDescriptor> {
        self.renderers
            .iter()
            .map(|renderer| renderer.descriptor().clone())
            .collect()
    }
}
