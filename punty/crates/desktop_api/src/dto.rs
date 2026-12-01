//! Wire contracts for the Python Punty API.
//!
//! These types describe serialized data only. They deliberately contain no control-plane
//! transition or policy logic. Extensible response objects retain additive fields so a newer
//! backend does not force the desktop to discard evidence it does not yet understand.

use std::collections::BTreeMap;
use std::fmt::{Display, Formatter};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub type JsonObject = BTreeMap<String, Value>;

macro_rules! opaque_id {
    ($name:ident) => {
        #[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
        #[serde(transparent)]
        pub struct $name(pub String);

        impl $name {
            pub fn new(value: impl Into<String>) -> Self {
                Self(value.into())
            }

            pub fn as_str(&self) -> &str {
                &self.0
            }
        }

        impl Display for $name {
            fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
                formatter.write_str(&self.0)
            }
        }

        impl From<&str> for $name {
            fn from(value: &str) -> Self {
                Self::new(value)
            }
        }

        impl From<String> for $name {
            fn from(value: String) -> Self {
                Self::new(value)
            }
        }
    };
}

macro_rules! open_string {
    ($name:ident) => {
        #[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
        #[serde(transparent)]
        pub struct $name(pub String);

        impl $name {
            pub fn new(value: impl Into<String>) -> Self {
                Self(value.into())
            }

            pub fn as_str(&self) -> &str {
                &self.0
            }
        }

        impl Display for $name {
            fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
                formatter.write_str(&self.0)
            }
        }

        impl From<&str> for $name {
            fn from(value: &str) -> Self {
                Self::new(value)
            }
        }

        impl From<String> for $name {
            fn from(value: String) -> Self {
                Self::new(value)
            }
        }
    };
}

opaque_id!(WorkspaceId);
opaque_id!(RunId);
opaque_id!(TurnId);
opaque_id!(TaskId);
opaque_id!(AgentDefinitionId);
opaque_id!(AgentInstanceId);
opaque_id!(TeamInstanceId);
opaque_id!(AgentMessageId);
opaque_id!(ApprovalId);
opaque_id!(ArtifactId);
opaque_id!(ContextId);
opaque_id!(ExecutionId);
opaque_id!(ScheduleId);
opaque_id!(KnowledgeBaseId);
opaque_id!(EventId);

open_string!(WorkspaceState);
open_string!(RunState);
open_string!(TaskState);
open_string!(AgentState);
open_string!(TeamState);
open_string!(ApprovalState);
open_string!(ExecutionState);
open_string!(ScheduleStatus);
open_string!(EventKind);
open_string!(GitStatusKind);

impl RunState {
    pub fn is_terminal(&self) -> bool {
        matches!(self.as_str(), "completed" | "failed" | "cancelled")
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InteractionMode {
    Discuss,
    Plan,
    Execute,
    Review,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ReasoningEffort {
    None,
    Enabled,
    Minimal,
    Low,
    Medium,
    High,
    Xhigh,
    Max,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AuthConfig {
    pub auth_required: bool,
    pub token_source: String,
    pub token_hint: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AuthSession {
    pub authenticated: bool,
    pub auth_required: bool,
    pub csrf_token: Option<String>,
    pub expires_at: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Health {
    pub status: String,
    pub mode: String,
    pub database: String,
    pub database_backend: String,
    #[serde(default)]
    pub execution_backends: JsonObject,
    pub event_vocabulary_size: u64,
    #[serde(default)]
    pub nats: Value,
    #[serde(default)]
    pub lancedb: Value,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Capabilities {
    pub mode: String,
    pub runtime: String,
    #[serde(default)]
    pub features: JsonObject,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

impl Capabilities {
    pub fn enabled(&self, name: &str) -> Option<bool> {
        self.features.get(name).and_then(Value::as_bool)
    }

    pub fn count(&self, name: &str) -> Option<u64> {
        self.features.get(name).and_then(Value::as_u64)
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct EventStreamCursorContract {
    pub field: String,
    pub scope: String,
    pub initial_value: u64,
    pub snapshot_page_size: usize,
    pub sse_query_parameter: String,
    pub last_event_id_is_cursor: bool,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct EventContract {
    pub api_version: String,
    pub envelope_version: u64,
    pub vocabulary_schema_version: u64,
    pub vocabulary_closed: bool,
    pub event_kinds: Vec<EventKind>,
    pub cursor: EventStreamCursorContract,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Workspace {
    pub id: WorkspaceId,
    pub name: String,
    pub root_path: String,
    pub state: WorkspaceState,
    pub version: u64,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CreateWorkspace {
    pub name: String,
    pub root_path: Option<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct UpdateWorkspace {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state: Option<WorkspaceState>,
}

/// The backend's read-only branch projection. Git discovery, repository validation, and all
/// command policy remain owned by the Python control plane.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct GitBranch {
    #[serde(default)]
    pub head: Option<String>,
    #[serde(default)]
    pub oid: Option<String>,
    #[serde(default)]
    pub upstream: Option<String>,
    #[serde(default)]
    pub ahead: u64,
    #[serde(default)]
    pub behind: u64,
    #[serde(default)]
    pub detached: bool,
    #[serde(default)]
    pub unborn: bool,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

/// One parsed porcelain-v2 status entry. `kind` is an open string so additive backend kinds are
/// retained rather than rejected by an older desktop.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct GitStatusEntry {
    pub path: String,
    #[serde(default)]
    pub original_path: Option<String>,
    pub kind: GitStatusKind,
    pub index_status: String,
    pub worktree_status: String,
    #[serde(default)]
    pub submodule: Option<String>,
    #[serde(default)]
    pub rename_score: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct WorkspaceGitStatus {
    pub workspace_id: WorkspaceId,
    pub workspace_state: WorkspaceState,
    pub repository: bool,
    pub clean: bool,
    #[serde(default)]
    pub branch: Option<GitBranch>,
    #[serde(default)]
    pub entries: Vec<GitStatusEntry>,
    #[serde(default)]
    pub truncated: bool,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

const fn default_git_context_lines() -> u8 {
    3
}

/// Query parameters accepted by the bounded Python Git diff projection. This is not a command
/// surface: callers can select only the backend-defined staged/path/context fields.
#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
pub struct WorkspaceGitDiffQuery {
    #[serde(default)]
    pub staged: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub path: Option<String>,
    #[serde(default = "default_git_context_lines")]
    pub context_lines: u8,
}

impl Default for WorkspaceGitDiffQuery {
    fn default() -> Self {
        Self {
            staged: false,
            path: None,
            context_lines: default_git_context_lines(),
        }
    }
}

impl WorkspaceGitDiffQuery {
    pub const MAX_CONTEXT_LINES: u8 = 20;
    pub const MAX_PATH_CHARACTERS: usize = 4_096;

    /// Mirrors FastAPI's scalar bounds before transport. Repository/path authorization is still
    /// evaluated only by the backend.
    pub fn validate(&self) -> Result<(), String> {
        if self.context_lines > Self::MAX_CONTEXT_LINES {
            return Err(format!(
                "Git diff context_lines must be at most {}",
                Self::MAX_CONTEXT_LINES
            ));
        }
        if let Some(path) = self.path.as_deref() {
            let length = path.chars().count();
            if length == 0 || length > Self::MAX_PATH_CHARACTERS {
                return Err(format!(
                    "Git diff path must contain between 1 and {} characters",
                    Self::MAX_PATH_CHARACTERS
                ));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct WorkspaceGitDiff {
    pub workspace_id: WorkspaceId,
    pub workspace_state: WorkspaceState,
    pub repository: bool,
    pub diff: String,
    pub staged: bool,
    #[serde(default)]
    pub path: Option<String>,
    pub context_lines: u8,
    #[serde(default)]
    pub truncated: bool,
    pub output_bytes: u64,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

impl WorkspaceGitDiff {
    pub fn query(&self) -> WorkspaceGitDiffQuery {
        WorkspaceGitDiffQuery {
            staged: self.staged,
            path: self.path.clone(),
            context_lines: self.context_lines,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Run {
    pub id: RunId,
    pub workspace_id: WorkspaceId,
    pub title: String,
    pub state: RunState,
    pub root_agent: String,
    #[serde(default)]
    pub root_agent_definition_id: Option<AgentDefinitionId>,
    pub model_profile: String,
    #[serde(default)]
    pub model_selection: Option<String>,
    pub budget_usd: f64,
    pub spent_usd: f64,
    pub version: u64,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CreateRun {
    pub title: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub initial_message: Option<String>,
    pub root_agent: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub root_agent_definition_id: Option<AgentDefinitionId>,
    pub model_profile: String,
    pub budget_usd: f64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct UpdateRunModel {
    pub model_profile: String,
    /// `None` deliberately serializes as JSON null and returns the run to profile routing.
    pub model_selection: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct SendMessage {
    /// Stable across transport retries and deliberately excluded from the JSON body.
    #[serde(skip)]
    pub idempotency_key: String,
    pub content: String,
    pub mode: InteractionMode,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub addressed_agent_id: Option<AgentInstanceId>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_profile_override: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<ReasoningEffort>,
}

static COMMAND_COUNTER: AtomicU64 = AtomicU64::new(0);

pub fn new_idempotency_key() -> String {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let counter = COMMAND_COUNTER.fetch_add(1, Ordering::Relaxed);
    format!("desktop-{}-{nanos}-{counter}", std::process::id())
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CommandReceipt {
    pub accepted: bool,
    pub run_id: RunId,
    pub queued_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Task {
    pub id: TaskId,
    pub run_id: RunId,
    pub title: String,
    pub description: String,
    pub state: TaskState,
    #[serde(default)]
    pub assignee_agent_instance_id: Option<AgentInstanceId>,
    pub ordinal: u64,
    #[serde(default = "default_version")]
    pub version: u64,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

fn default_version() -> u64 {
    1
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CreateTask {
    pub title: String,
    pub description: String,
    pub state: TaskState,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub assignee_agent_instance_id: Option<AgentInstanceId>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct UpdateTask {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub description: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub state: Option<TaskState>,
    /// `Some(None)` explicitly unassigns; `None` leaves the assignment unchanged.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub assignee_agent_instance_id: Option<Option<AgentInstanceId>>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AgentInstance {
    pub id: AgentInstanceId,
    pub run_id: RunId,
    pub definition_id: AgentDefinitionId,
    pub name: String,
    pub title: String,
    pub state: AgentState,
    #[serde(default)]
    pub parent_agent_instance_id: Option<AgentInstanceId>,
    pub model_profile: String,
    #[serde(default)]
    pub workspace_path: Option<String>,
    #[serde(default = "default_version")]
    pub version: u64,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct TeamInstance {
    pub id: TeamInstanceId,
    pub run_id: RunId,
    pub topology: String,
    pub state: TeamState,
    #[serde(default)]
    pub root_agent_instance_id: Option<AgentInstanceId>,
    #[serde(default)]
    pub member_ids: Vec<AgentInstanceId>,
    #[serde(default)]
    pub definition: JsonObject,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AgentInstructions {
    pub system: String,
    #[serde(default)]
    pub task_template: Option<String>,
    #[serde(default)]
    pub modules: Vec<String>,
    #[serde(default)]
    pub examples: Vec<Value>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AgentModelPolicy {
    pub profile: String,
    #[serde(default)]
    pub model_selection: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AgentCapabilities {
    #[serde(default)]
    pub tools: Vec<String>,
    pub maximum_side_effect: String,
    #[serde(default)]
    pub connection_ids: Vec<String>,
    #[serde(default)]
    pub mcp_servers: Vec<String>,
    #[serde(default)]
    pub api_scopes: Vec<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AgentDefinition {
    #[serde(default)]
    pub id: Option<AgentDefinitionId>,
    pub schema_version: u64,
    #[serde(default)]
    pub version: Option<String>,
    pub name: String,
    pub title: String,
    pub description: String,
    pub source: String,
    pub status: String,
    pub instructions: AgentInstructions,
    pub model_policy: AgentModelPolicy,
    pub capabilities: AgentCapabilities,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

impl AgentDefinition {
    pub fn id(&self) -> Option<&AgentDefinitionId> {
        self.id.as_ref()
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Approval {
    pub id: ApprovalId,
    pub workspace_id: WorkspaceId,
    pub run_id: RunId,
    pub state: ApprovalState,
    pub kind: String,
    pub title: String,
    pub summary: String,
    #[serde(default)]
    pub details: JsonObject,
    pub created_at: String,
    #[serde(default)]
    pub decided_at: Option<String>,
    #[serde(default)]
    pub decision_comment: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalChoice {
    Approve,
    Deny,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalScope {
    Once,
    Run,
    Workspace,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DecideApproval {
    pub decision: ApprovalChoice,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub comment: Option<String>,
    pub scope: ApprovalScope,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ModelEntry {
    pub provider: String,
    pub model: String,
    #[serde(default)]
    pub profiles: Vec<String>,
    #[serde(default)]
    pub capabilities: Vec<String>,
    pub context_tokens: u64,
    pub local: bool,
    pub enabled: bool,
    pub healthy: bool,
    pub priority: i64,
    #[serde(default)]
    pub cost_input_per_million: f64,
    #[serde(default)]
    pub cost_output_per_million: f64,
    #[serde(default)]
    pub metadata: JsonObject,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

impl ModelEntry {
    pub fn selection(&self) -> String {
        format!("{}:{}", self.provider, self.model)
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ModelProvider {
    pub id: String,
    pub title: String,
    pub credential_env: String,
    pub credential_configured: bool,
    pub adapter_registered: bool,
    pub local: bool,
    pub description: String,
    pub model_count: u64,
    #[serde(default)]
    pub optional_dependency: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DiscoveredModel {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub context_length: u64,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub capabilities: Vec<String>,
    #[serde(default)]
    pub local: bool,
    #[serde(default)]
    pub input_price: Option<f64>,
    #[serde(default)]
    pub output_price: Option<f64>,
    #[serde(default)]
    pub metadata: JsonObject,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct RegisterModel {
    pub provider: String,
    pub model: String,
    pub profiles: Vec<String>,
    pub capabilities: Vec<String>,
    pub context_tokens: u64,
    pub priority: i64,
    #[serde(default)]
    pub cost_input_per_million: f64,
    #[serde(default)]
    pub cost_output_per_million: f64,
    #[serde(default)]
    pub metadata: JsonObject,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct UpdateModel {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub healthy: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub priority: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub context_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub profiles: Option<Vec<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub capabilities: Option<Vec<String>>,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct RemovedModel {
    pub provider: String,
    pub model: String,
    pub removed: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Artifact {
    pub id: ArtifactId,
    pub workspace_id: WorkspaceId,
    #[serde(default)]
    pub run_id: Option<RunId>,
    pub name: String,
    pub media_type: String,
    pub sha256: String,
    pub size_bytes: u64,
    #[serde(default)]
    pub metadata: JsonObject,
    pub created_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ArtifactInteraction {
    pub event_id: EventId,
    pub sequence: u64,
    pub occurred_at: String,
    #[serde(default)]
    pub patch: JsonObject,
    #[serde(default)]
    pub interaction: JsonObject,
    pub actor: Actor,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ArtifactState {
    pub artifact_id: ArtifactId,
    pub revision: u64,
    pub committed_revision: u64,
    #[serde(default)]
    pub values: JsonObject,
    #[serde(default)]
    pub draft_values: JsonObject,
    #[serde(default)]
    pub committed_values: JsonObject,
    pub dirty: bool,
    #[serde(default)]
    pub interactions: Vec<ArtifactInteraction>,
    #[serde(default)]
    pub updated_at: Option<String>,
    #[serde(default)]
    pub commit_event_id: Option<EventId>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CreateArtifact {
    pub name: String,
    pub media_type: String,
    pub content: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub run_id: Option<RunId>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct UpdateArtifactState {
    pub patch: JsonObject,
    #[serde(default)]
    pub interaction: JsonObject,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub base_revision: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CommitArtifactState {
    pub send_to_agent: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub addressed_agent_id: Option<AgentInstanceId>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ScheduleTiming {
    Once {
        run_at: String,
    },
    Interval {
        every: u64,
        unit: String,
        #[serde(default)]
        start_at: Option<String>,
    },
    Daily {
        local_time: String,
        timezone: String,
    },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Schedule {
    pub id: ScheduleId,
    pub workspace_id: WorkspaceId,
    pub title: String,
    pub prompt: String,
    pub mode: InteractionMode,
    pub agent_definition_id: AgentDefinitionId,
    pub model_profile: String,
    #[serde(default)]
    pub model_selection: Option<String>,
    pub budget_usd: f64,
    pub enabled: bool,
    pub status: ScheduleStatus,
    pub schedule: ScheduleTiming,
    #[serde(default)]
    pub next_run_at: Option<String>,
    #[serde(default)]
    pub last_run_at: Option<String>,
    #[serde(default)]
    pub last_run_id: Option<RunId>,
    #[serde(default)]
    pub last_error: Option<String>,
    pub version: u64,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default)]
    pub archived_at: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CreateSchedule {
    pub title: String,
    pub prompt: String,
    pub mode: InteractionMode,
    pub agent_definition_id: AgentDefinitionId,
    pub model_profile: String,
    pub model_selection: Option<String>,
    pub budget_usd: f64,
    pub enabled: bool,
    pub schedule: ScheduleTiming,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct UpdateSchedule {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub prompt: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub mode: Option<InteractionMode>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub agent_definition_id: Option<AgentDefinitionId>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_profile: Option<String>,
    /// `Some(None)` removes a pin; `None` leaves the field unchanged.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub model_selection: Option<Option<String>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub budget_usd: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub schedule: Option<ScheduleTiming>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct KnowledgeBase {
    pub id: KnowledgeBaseId,
    pub workspace_id: WorkspaceId,
    pub name: String,
    pub kind: String,
    pub source: String,
    pub status: String,
    pub attached: bool,
    #[serde(default)]
    pub permissions: Vec<String>,
    #[serde(default)]
    pub retrieval: JsonObject,
    pub memory_write_mode: String,
    pub size_bytes: u64,
    pub created_at: String,
    pub updated_at: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CreateKnowledgeBase {
    pub name: String,
    pub kind: String,
    pub source: String,
    pub permissions: Vec<String>,
    pub retrieval: JsonObject,
    pub memory_write_mode: String,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct UpdateKnowledgeBase {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub attached: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub retrieval: Option<JsonObject>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub memory_write_mode: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub reindex: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ToolManifest {
    pub name: String,
    pub version: String,
    pub title: String,
    pub description: String,
    pub source: String,
    pub side_effect: String,
    pub execution_backend: String,
    pub timeout_seconds: u64,
    pub enabled: bool,
    pub trust: String,
    #[serde(default)]
    pub input_schema: JsonObject,
    #[serde(default)]
    pub output_schema: JsonObject,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct UpdateTool {
    pub enabled: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FileEntry {
    pub path: String,
    pub kind: String,
    pub size_bytes: u64,
    pub modified_ns: u64,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct FileContents {
    pub path: String,
    pub content: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct WriteFile {
    pub path: String,
    pub content: String,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct DeleteFileReceipt {
    pub path: String,
    pub deleted: bool,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ContextSource {
    pub source_id: String,
    pub source_type: String,
    pub reference: String,
    pub title: String,
    pub content: String,
    pub trust: String,
    pub instruction_authority: String,
    pub token_estimate: u64,
    #[serde(default)]
    pub transformations: Vec<String>,
    #[serde(default)]
    pub metadata: JsonObject,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ContextManifest {
    pub schema_version: u64,
    pub context_id: ContextId,
    pub workspace_id: WorkspaceId,
    pub run_id: RunId,
    pub agent_instance_id: AgentInstanceId,
    pub model_profile: String,
    pub max_input_tokens: u64,
    pub reserved_output_tokens: u64,
    pub total_estimated_tokens: u64,
    #[serde(default)]
    pub sources: Vec<ContextSource>,
    #[serde(default)]
    pub omitted_sources: Vec<JsonObject>,
    pub created_at: String,
    #[serde(default)]
    pub metadata: JsonObject,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ExecutionJob {
    pub id: ExecutionId,
    pub workspace_id: WorkspaceId,
    pub run_id: RunId,
    #[serde(default)]
    pub agent_instance_id: Option<AgentInstanceId>,
    #[serde(default)]
    pub tool_call_id: Option<String>,
    pub tool_name: String,
    pub backend: String,
    pub state: ExecutionState,
    #[serde(default)]
    pub envelope: JsonObject,
    #[serde(default)]
    pub result: Option<JsonObject>,
    pub created_at: String,
    #[serde(default)]
    pub started_at: Option<String>,
    #[serde(default)]
    pub completed_at: Option<String>,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Actor {
    #[serde(rename = "type")]
    pub kind: String,
    pub id: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct AggregateRef {
    #[serde(rename = "type")]
    pub kind: String,
    pub id: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct EventEnvelope {
    pub event_id: EventId,
    pub event_kind: EventKind,
    pub event_version: u64,
    pub sequence: u64,
    pub global_sequence: u64,
    pub occurred_at: String,
    pub workspace_id: WorkspaceId,
    #[serde(default)]
    pub run_id: Option<RunId>,
    #[serde(default)]
    pub turn_id: Option<TurnId>,
    #[serde(default)]
    pub task_id: Option<TaskId>,
    #[serde(default)]
    pub agent_instance_id: Option<AgentInstanceId>,
    pub aggregate: AggregateRef,
    pub actor: Actor,
    pub correlation_id: String,
    #[serde(default)]
    pub causation_id: Option<String>,
    #[serde(default)]
    pub payload: JsonObject,
    #[serde(default)]
    pub metadata: JsonObject,
    #[serde(default)]
    pub previous_hash: Option<String>,
    pub event_hash: String,
    #[serde(default, flatten)]
    pub extra: JsonObject,
}

impl EventEnvelope {
    pub fn is_unknown_to<'a>(&self, known: impl IntoIterator<Item = &'a str>) -> bool {
        !known
            .into_iter()
            .any(|kind| kind == self.event_kind.as_str())
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct EventChainStatus {
    pub valid: bool,
    pub failed_event_id: Option<EventId>,
    pub latest_sequence: u64,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ProblemDetails {
    #[serde(rename = "type", default = "about_blank")]
    pub problem_type: String,
    pub title: String,
    pub status: u16,
    pub detail: String,
    #[serde(default)]
    pub code: String,
    #[serde(default)]
    pub instance: Option<String>,
    #[serde(default)]
    pub extra: Option<JsonObject>,
    #[serde(default, flatten)]
    pub extensions: JsonObject,
}

fn about_blank() -> String {
    "about:blank".to_owned()
}
