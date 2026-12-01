use std::fmt::{Display, Formatter};

use desktop_api::{
    AgentDefinition, AgentDefinitionId, AgentInstanceId, ApprovalId, ArtifactId,
    CommitArtifactState, CreateArtifact, CreateKnowledgeBase, CreateRun, CreateSchedule,
    CreateTask, CreateWorkspace, DecideApproval, InteractionMode, KnowledgeBaseId, ReasoningEffort,
    RegisterModel, RunId, ScheduleId, SendMessage, TaskId, UpdateArtifactState,
    UpdateKnowledgeBase, UpdateModel, UpdateSchedule, UpdateTask, UpdateWorkspace,
    WorkspaceGitDiffQuery, WorkspaceId, WriteFile,
};
use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::model::LocalPreferences;

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(transparent)]
pub struct ActionId(pub String);

impl ActionId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl Display for ActionId {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.0)
    }
}

impl From<&str> for ActionId {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

impl From<String> for ActionId {
    fn from(value: String) -> Self {
        Self::new(value)
    }
}

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(transparent)]
pub struct ConfigPageId(pub String);

impl ConfigPageId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl From<&str> for ConfigPageId {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

impl From<String> for ConfigPageId {
    fn from(value: String) -> Self {
        Self::new(value)
    }
}

impl Display for ConfigPageId {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.0)
    }
}

/// Stable operation vocabulary used by status surfaces. Unlike `DesktopAction`, this type is
/// deliberately payload-free, so a renderer can name an in-flight or failed operation without
/// inspecting (or accidentally displaying) command contents.
#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum OperationKind {
    CreateWorkspace,
    UpdateWorkspace,
    ArchiveWorkspace,
    SelectWorkspace,
    CreateRun,
    SelectRun,
    SelectAgent,
    SendMessage,
    DecideApproval,
    CancelRun,
    CreateTask,
    UpdateTask,
    DeleteTask,
    CreateAgentDefinition,
    ReplaceAgentDefinition,
    RetireAgentDefinition,
    LoadAgentDefinition,
    SetToolEnabled,
    CreateSchedule,
    CreateKnowledgeBase,
    UpdateKnowledgeBase,
    UpdateSchedule,
    ArchiveSchedule,
    SetScheduleEnabled,
    RunScheduleNow,
    LoadWorkspaceGit,
    VerifyEventChain,
    OpenFile,
    WriteFile,
    DeleteFile,
    UploadFile,
    DownloadFile,
    ExportWorkspaceArchive,
    OpenArtifact,
    CreateArtifact,
    LoadArtifactState,
    UpdateArtifactState,
    CommitArtifactState,
    DownloadArtifact,
    DiscoverModels,
    RegisterModel,
    UpdateModel,
    RemoveModel,
    RefreshModel,
    LoadModelHealth,
    LoadModelLeases,
    CloseResource,
    UpdateInference,
    UpdateTurnPreferences,
    SwitchConfigPage,
    UpdateLocalPreferences,
}

impl OperationKind {
    /// Short presentation-safe label suitable for a progress row or alert title.
    pub const fn label(self) -> &'static str {
        match self {
            Self::CreateWorkspace => "Create workspace",
            Self::UpdateWorkspace => "Update workspace",
            Self::ArchiveWorkspace => "Archive workspace",
            Self::SelectWorkspace => "Load workspace",
            Self::CreateRun => "Create run",
            Self::SelectRun => "Load run",
            Self::SelectAgent => "Select agent",
            Self::SendMessage => "Send message",
            Self::DecideApproval => "Decide approval",
            Self::CancelRun => "Cancel run",
            Self::CreateTask => "Create task",
            Self::UpdateTask => "Update task",
            Self::DeleteTask => "Delete task",
            Self::CreateAgentDefinition => "Create agent definition",
            Self::ReplaceAgentDefinition => "Replace agent definition",
            Self::RetireAgentDefinition => "Retire agent definition",
            Self::LoadAgentDefinition => "Load agent definition",
            Self::SetToolEnabled => "Update tool",
            Self::CreateSchedule => "Create schedule",
            Self::CreateKnowledgeBase => "Create knowledge base",
            Self::UpdateKnowledgeBase => "Update knowledge base",
            Self::UpdateSchedule => "Update schedule",
            Self::ArchiveSchedule => "Archive schedule",
            Self::SetScheduleEnabled => "Update schedule state",
            Self::RunScheduleNow => "Run schedule",
            Self::LoadWorkspaceGit => "Load Git status",
            Self::VerifyEventChain => "Verify event chain",
            Self::OpenFile => "Open file",
            Self::WriteFile => "Write file",
            Self::DeleteFile => "Delete file",
            Self::UploadFile => "Upload file",
            Self::DownloadFile => "Download file",
            Self::ExportWorkspaceArchive => "Export workspace archive",
            Self::OpenArtifact => "Open artifact",
            Self::CreateArtifact => "Create artifact",
            Self::LoadArtifactState => "Load artifact state",
            Self::UpdateArtifactState => "Update artifact state",
            Self::CommitArtifactState => "Commit artifact state",
            Self::DownloadArtifact => "Download artifact",
            Self::DiscoverModels => "Discover models",
            Self::RegisterModel => "Register model",
            Self::UpdateModel => "Update model",
            Self::RemoveModel => "Remove model",
            Self::RefreshModel => "Refresh model capabilities",
            Self::LoadModelHealth => "Load model health",
            Self::LoadModelLeases => "Load model leases",
            Self::CloseResource => "Close resource",
            Self::UpdateInference => "Update inference settings",
            Self::UpdateTurnPreferences => "Update turn settings",
            Self::SwitchConfigPage => "Open settings page",
            Self::UpdateLocalPreferences => "Save desktop settings",
        }
    }
}

impl Display for OperationKind {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.label())
    }
}

/// Renderable identity for one operation. `target` is limited to an opaque resource identity (or
/// a workspace-relative path) and never contains a message body, credential, or definition body.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct OperationIdentity {
    pub kind: OperationKind,
    pub target: Option<String>,
}

/// Explicit operator-selected local destination for a backend download/export. Native platform
/// adapters may populate this after a save dialog; the effect layer never invents a destination.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FileTransferDestination {
    pub path: String,
    pub overwrite: bool,
}

/// Explicit operator-selected source and backend upload metadata. Reading the source remains an
/// application effect and therefore never occurs in widgets or the state reducer.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FileUploadRequest {
    pub source_path: String,
    pub filename: String,
    pub target_dir: String,
    pub overwrite: bool,
    pub media_type: String,
}

impl OperationIdentity {
    pub fn label(&self) -> &'static str {
        self.kind.label()
    }
}

/// Intent emitted by widgets. This enum contains no service handles and performs no effects.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub enum DesktopAction {
    CreateWorkspace {
        request: CreateWorkspace,
    },
    UpdateWorkspace {
        workspace_id: WorkspaceId,
        request: UpdateWorkspace,
    },
    ArchiveWorkspace {
        workspace_id: WorkspaceId,
    },
    SelectWorkspace {
        workspace_id: WorkspaceId,
    },
    CreateRun {
        workspace_id: WorkspaceId,
        request: Box<CreateRun>,
    },
    SelectRun {
        run_id: RunId,
    },
    SelectAgent {
        run_id: RunId,
        agent_instance_id: AgentInstanceId,
    },
    SendMessage {
        run_id: RunId,
        request: SendMessage,
    },
    DecideApproval {
        approval_id: ApprovalId,
        request: DecideApproval,
    },
    CancelRun {
        run_id: RunId,
    },
    CreateTask {
        run_id: RunId,
        request: CreateTask,
    },
    UpdateTask {
        task_id: TaskId,
        request: UpdateTask,
    },
    DeleteTask {
        task_id: TaskId,
    },
    CreateAgentDefinition {
        definition: Box<AgentDefinition>,
    },
    ReplaceAgentDefinition {
        definition_id: AgentDefinitionId,
        definition: Box<AgentDefinition>,
    },
    RetireAgentDefinition {
        definition_id: AgentDefinitionId,
    },
    LoadAgentDefinition {
        definition_id: AgentDefinitionId,
    },
    SetToolEnabled {
        tool_name: String,
        enabled: bool,
    },
    CreateSchedule {
        workspace_id: WorkspaceId,
        request: Box<CreateSchedule>,
    },
    CreateKnowledgeBase {
        workspace_id: WorkspaceId,
        request: CreateKnowledgeBase,
    },
    UpdateKnowledgeBase {
        knowledge_base_id: KnowledgeBaseId,
        request: UpdateKnowledgeBase,
    },
    UpdateSchedule {
        schedule_id: ScheduleId,
        request: Box<UpdateSchedule>,
    },
    ArchiveSchedule {
        schedule_id: ScheduleId,
    },
    SetScheduleEnabled {
        schedule_id: ScheduleId,
        enabled: bool,
    },
    RunScheduleNow {
        schedule_id: ScheduleId,
    },
    /// Refreshes the backend-governed read-only Git status and one bounded diff projection.
    LoadWorkspaceGit {
        workspace_id: WorkspaceId,
        diff_query: WorkspaceGitDiffQuery,
    },
    VerifyEventChain {
        run_id: RunId,
    },
    OpenFile {
        workspace_id: WorkspaceId,
        path: String,
    },
    WriteFile {
        workspace_id: WorkspaceId,
        request: WriteFile,
    },
    DeleteFile {
        workspace_id: WorkspaceId,
        path: String,
    },
    UploadFile {
        workspace_id: WorkspaceId,
        request: FileUploadRequest,
    },
    DownloadFile {
        workspace_id: WorkspaceId,
        path: String,
        destination: FileTransferDestination,
    },
    ExportWorkspaceArchive {
        workspace_id: WorkspaceId,
        destination: FileTransferDestination,
    },
    OpenArtifact {
        artifact_id: ArtifactId,
    },
    CreateArtifact {
        workspace_id: WorkspaceId,
        request: CreateArtifact,
    },
    LoadArtifactState {
        artifact_id: ArtifactId,
    },
    UpdateArtifactState {
        artifact_id: ArtifactId,
        request: UpdateArtifactState,
    },
    CommitArtifactState {
        artifact_id: ArtifactId,
        request: CommitArtifactState,
    },
    DownloadArtifact {
        artifact_id: ArtifactId,
        destination: FileTransferDestination,
    },
    DiscoverModels {
        provider: String,
    },
    RegisterModel {
        request: RegisterModel,
    },
    UpdateModel {
        provider: String,
        model: String,
        request: UpdateModel,
    },
    RemoveModel {
        provider: String,
        model: String,
    },
    RefreshModel {
        provider: String,
        model: String,
    },
    LoadModelHealth,
    LoadModelLeases,
    CloseResource,
    UpdateInference {
        run_id: RunId,
        model_profile: String,
        model_selection: Option<String>,
    },
    /// Presentation-only composer controls. For nullable values, outer `None` means no change and
    /// `Some(None)` returns the control to Auto.
    UpdateTurnPreferences {
        run_id: RunId,
        mode: Option<InteractionMode>,
        model_profile_override: Option<Option<String>>,
        reasoning_effort: Option<Option<ReasoningEffort>>,
    },
    SwitchConfigPage {
        page_id: ConfigPageId,
    },
    UpdateLocalPreferences {
        preferences: LocalPreferences,
    },
}

impl DesktopAction {
    /// Returns the payload-free identity retained alongside pending and dispatch-failure state.
    pub fn operation_identity(&self) -> OperationIdentity {
        let (kind, target) = match self {
            Self::CreateWorkspace { .. } => (OperationKind::CreateWorkspace, None),
            Self::UpdateWorkspace { workspace_id, .. } => (
                OperationKind::UpdateWorkspace,
                Some(workspace_id.to_string()),
            ),
            Self::ArchiveWorkspace { workspace_id } => (
                OperationKind::ArchiveWorkspace,
                Some(workspace_id.to_string()),
            ),
            Self::SelectWorkspace { workspace_id } => (
                OperationKind::SelectWorkspace,
                Some(workspace_id.to_string()),
            ),
            Self::CreateRun { workspace_id, .. } => {
                (OperationKind::CreateRun, Some(workspace_id.to_string()))
            }
            Self::SelectRun { run_id } => (OperationKind::SelectRun, Some(run_id.to_string())),
            Self::SelectAgent {
                agent_instance_id, ..
            } => (
                OperationKind::SelectAgent,
                Some(agent_instance_id.to_string()),
            ),
            Self::SendMessage { run_id, .. } => {
                (OperationKind::SendMessage, Some(run_id.to_string()))
            }
            Self::DecideApproval { approval_id, .. } => {
                (OperationKind::DecideApproval, Some(approval_id.to_string()))
            }
            Self::CancelRun { run_id } => (OperationKind::CancelRun, Some(run_id.to_string())),
            Self::CreateTask { run_id, .. } => {
                (OperationKind::CreateTask, Some(run_id.to_string()))
            }
            Self::UpdateTask { task_id, .. } => {
                (OperationKind::UpdateTask, Some(task_id.to_string()))
            }
            Self::DeleteTask { task_id } => (OperationKind::DeleteTask, Some(task_id.to_string())),
            Self::CreateAgentDefinition { .. } => (OperationKind::CreateAgentDefinition, None),
            Self::ReplaceAgentDefinition { definition_id, .. } => (
                OperationKind::ReplaceAgentDefinition,
                Some(definition_id.to_string()),
            ),
            Self::RetireAgentDefinition { definition_id } => (
                OperationKind::RetireAgentDefinition,
                Some(definition_id.to_string()),
            ),
            Self::LoadAgentDefinition { definition_id } => (
                OperationKind::LoadAgentDefinition,
                Some(definition_id.to_string()),
            ),
            Self::SetToolEnabled { tool_name, .. } => {
                (OperationKind::SetToolEnabled, Some(tool_name.clone()))
            }
            Self::CreateSchedule { workspace_id, .. } => (
                OperationKind::CreateSchedule,
                Some(workspace_id.to_string()),
            ),
            Self::CreateKnowledgeBase { workspace_id, .. } => (
                OperationKind::CreateKnowledgeBase,
                Some(workspace_id.to_string()),
            ),
            Self::UpdateKnowledgeBase {
                knowledge_base_id, ..
            } => (
                OperationKind::UpdateKnowledgeBase,
                Some(knowledge_base_id.to_string()),
            ),
            Self::UpdateSchedule { schedule_id, .. } => {
                (OperationKind::UpdateSchedule, Some(schedule_id.to_string()))
            }
            Self::ArchiveSchedule { schedule_id } => (
                OperationKind::ArchiveSchedule,
                Some(schedule_id.to_string()),
            ),
            Self::SetScheduleEnabled { schedule_id, .. } => (
                OperationKind::SetScheduleEnabled,
                Some(schedule_id.to_string()),
            ),
            Self::RunScheduleNow { schedule_id } => {
                (OperationKind::RunScheduleNow, Some(schedule_id.to_string()))
            }
            Self::LoadWorkspaceGit { workspace_id, .. } => (
                OperationKind::LoadWorkspaceGit,
                Some(workspace_id.to_string()),
            ),
            Self::VerifyEventChain { run_id } => {
                (OperationKind::VerifyEventChain, Some(run_id.to_string()))
            }
            Self::OpenFile { path, .. } => (OperationKind::OpenFile, Some(path.clone())),
            Self::WriteFile { request, .. } => {
                (OperationKind::WriteFile, Some(request.path.clone()))
            }
            Self::DeleteFile { path, .. } => (OperationKind::DeleteFile, Some(path.clone())),
            Self::UploadFile { request, .. } => {
                (OperationKind::UploadFile, Some(request.filename.clone()))
            }
            Self::DownloadFile { path, .. } => (OperationKind::DownloadFile, Some(path.clone())),
            Self::ExportWorkspaceArchive { workspace_id, .. } => (
                OperationKind::ExportWorkspaceArchive,
                Some(workspace_id.to_string()),
            ),
            Self::OpenArtifact { artifact_id } => {
                (OperationKind::OpenArtifact, Some(artifact_id.to_string()))
            }
            Self::CreateArtifact { workspace_id, .. } => (
                OperationKind::CreateArtifact,
                Some(workspace_id.to_string()),
            ),
            Self::LoadArtifactState { artifact_id } => (
                OperationKind::LoadArtifactState,
                Some(artifact_id.to_string()),
            ),
            Self::UpdateArtifactState { artifact_id, .. } => (
                OperationKind::UpdateArtifactState,
                Some(artifact_id.to_string()),
            ),
            Self::CommitArtifactState { artifact_id, .. } => (
                OperationKind::CommitArtifactState,
                Some(artifact_id.to_string()),
            ),
            Self::DownloadArtifact { artifact_id, .. } => (
                OperationKind::DownloadArtifact,
                Some(artifact_id.to_string()),
            ),
            Self::DiscoverModels { provider } => {
                (OperationKind::DiscoverModels, Some(provider.clone()))
            }
            Self::RegisterModel { request } => (
                OperationKind::RegisterModel,
                Some(format!("{}:{}", request.provider, request.model)),
            ),
            Self::UpdateModel {
                provider, model, ..
            } => (
                OperationKind::UpdateModel,
                Some(format!("{provider}:{model}")),
            ),
            Self::RemoveModel { provider, model } => (
                OperationKind::RemoveModel,
                Some(format!("{provider}:{model}")),
            ),
            Self::RefreshModel { provider, model } => (
                OperationKind::RefreshModel,
                Some(format!("{provider}:{model}")),
            ),
            Self::LoadModelHealth => (OperationKind::LoadModelHealth, None),
            Self::LoadModelLeases => (OperationKind::LoadModelLeases, None),
            Self::CloseResource => (OperationKind::CloseResource, None),
            Self::UpdateInference { run_id, .. } => {
                (OperationKind::UpdateInference, Some(run_id.to_string()))
            }
            Self::UpdateTurnPreferences { run_id, .. } => (
                OperationKind::UpdateTurnPreferences,
                Some(run_id.to_string()),
            ),
            Self::SwitchConfigPage { page_id } => {
                (OperationKind::SwitchConfigPage, Some(page_id.to_string()))
            }
            Self::UpdateLocalPreferences { .. } => (OperationKind::UpdateLocalPreferences, None),
        };
        OperationIdentity { kind, target }
    }
}

#[derive(Clone, Debug, Error, Eq, PartialEq)]
#[error("action dispatch failed: {message}")]
pub struct DispatchError {
    pub message: String,
}

/// Implemented by the application effect coordinator, never by an individual widget.
pub trait ActionDispatcher: Send + Sync {
    fn dispatch(&self, action: DesktopAction) -> Result<ActionId, DispatchError>;
}
