use std::pin::Pin;

use async_trait::async_trait;
use futures::Stream;

use crate::dto::*;
use crate::error::ApiError;

#[derive(Clone, Debug, PartialEq)]
pub enum EventStreamMessage {
    Event(Box<EventEnvelope>),
    Heartbeat { comment: String },
}

pub type EventStream = Pin<Box<dyn Stream<Item = Result<EventStreamMessage, ApiError>> + Send>>;

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct ApprovalFilter {
    pub state: Option<String>,
    pub run_id: Option<RunId>,
}

#[async_trait]
pub trait PuntyApi: Send + Sync {
    async fn auth_config(&self) -> Result<AuthConfig, ApiError>;
    async fn health(&self) -> Result<Health, ApiError>;
    async fn capabilities(&self) -> Result<Capabilities, ApiError>;
    async fn event_contract(&self) -> Result<EventContract, ApiError>;

    async fn list_workspaces(&self) -> Result<Vec<Workspace>, ApiError>;
    async fn create_workspace(&self, request: &CreateWorkspace) -> Result<Workspace, ApiError>;
    async fn update_workspace(
        &self,
        workspace_id: &WorkspaceId,
        request: &UpdateWorkspace,
    ) -> Result<Workspace, ApiError>;
    async fn workspace_git_status(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<WorkspaceGitStatus, ApiError>;
    async fn workspace_git_diff(
        &self,
        workspace_id: &WorkspaceId,
        query: &WorkspaceGitDiffQuery,
    ) -> Result<WorkspaceGitDiff, ApiError>;

    async fn list_runs(&self, workspace_id: &WorkspaceId) -> Result<Vec<Run>, ApiError>;
    async fn get_run(&self, run_id: &RunId) -> Result<Run, ApiError>;
    async fn create_run(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateRun,
        idempotency_key: Option<&str>,
    ) -> Result<Run, ApiError>;
    async fn update_run_model(
        &self,
        run_id: &RunId,
        request: &UpdateRunModel,
    ) -> Result<Run, ApiError>;
    /// The request carries a stable key so a transport retry cannot duplicate a turn.
    async fn send_message(
        &self,
        run_id: &RunId,
        request: &SendMessage,
    ) -> Result<CommandReceipt, ApiError>;
    async fn cancel_run(&self, run_id: &RunId) -> Result<Run, ApiError>;

    async fn event_snapshot(
        &self,
        run_id: &RunId,
        after_sequence: u64,
    ) -> Result<Vec<EventEnvelope>, ApiError>;
    async fn event_stream(
        &self,
        run_id: &RunId,
        after_sequence: u64,
        kinds: &[EventKind],
    ) -> Result<EventStream, ApiError>;
    async fn verify_event_chain(&self, run_id: &RunId) -> Result<EventChainStatus, ApiError>;

    async fn list_tasks(&self, run_id: &RunId) -> Result<Vec<Task>, ApiError>;
    async fn create_task(&self, run_id: &RunId, request: &CreateTask) -> Result<Task, ApiError>;
    async fn update_task(&self, task_id: &TaskId, request: &UpdateTask) -> Result<Task, ApiError>;
    async fn delete_task(&self, task_id: &TaskId) -> Result<Task, ApiError>;

    async fn list_agents(&self, run_id: &RunId) -> Result<Vec<AgentInstance>, ApiError>;
    async fn list_teams(&self, run_id: &RunId) -> Result<Vec<TeamInstance>, ApiError>;
    async fn list_agent_definitions(&self) -> Result<Vec<AgentDefinition>, ApiError>;
    async fn get_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
    ) -> Result<AgentDefinition, ApiError>;
    async fn create_agent_definition(
        &self,
        definition: &AgentDefinition,
    ) -> Result<AgentDefinition, ApiError>;
    async fn replace_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
        definition: &AgentDefinition,
    ) -> Result<AgentDefinition, ApiError>;
    async fn retire_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
    ) -> Result<AgentDefinition, ApiError>;
    async fn list_contexts(&self, run_id: &RunId) -> Result<Vec<ContextManifest>, ApiError>;
    async fn list_executions(&self, run_id: &RunId) -> Result<Vec<ExecutionJob>, ApiError>;

    async fn list_approvals(&self, filter: &ApprovalFilter) -> Result<Vec<Approval>, ApiError>;
    async fn decide_approval(
        &self,
        approval_id: &ApprovalId,
        request: &DecideApproval,
    ) -> Result<Approval, ApiError>;

    async fn list_models(&self) -> Result<Vec<ModelEntry>, ApiError>;
    async fn list_model_providers(&self) -> Result<Vec<ModelProvider>, ApiError>;
    async fn discover_models(&self, provider: &str) -> Result<Vec<DiscoveredModel>, ApiError>;
    async fn register_model(&self, request: &RegisterModel) -> Result<ModelEntry, ApiError>;
    async fn update_model(
        &self,
        provider: &str,
        model: &str,
        request: &UpdateModel,
    ) -> Result<ModelEntry, ApiError>;
    async fn remove_model(&self, provider: &str, model: &str) -> Result<RemovedModel, ApiError>;
    async fn refresh_model(&self, provider: &str, model: &str) -> Result<ModelEntry, ApiError>;
    async fn model_health(&self) -> Result<Vec<JsonObject>, ApiError>;
    async fn model_leases(&self) -> Result<JsonObject, ApiError>;
    async fn list_artifacts(
        &self,
        workspace_id: &WorkspaceId,
        run_id: Option<&RunId>,
    ) -> Result<Vec<Artifact>, ApiError>;
    async fn create_artifact(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateArtifact,
    ) -> Result<Artifact, ApiError>;
    async fn artifact_state(&self, artifact_id: &ArtifactId) -> Result<ArtifactState, ApiError>;
    async fn update_artifact_state(
        &self,
        artifact_id: &ArtifactId,
        request: &UpdateArtifactState,
    ) -> Result<ArtifactState, ApiError>;
    async fn commit_artifact_state(
        &self,
        artifact_id: &ArtifactId,
        request: &CommitArtifactState,
    ) -> Result<ArtifactState, ApiError>;
    async fn download_artifact(&self, artifact_id: &ArtifactId) -> Result<Vec<u8>, ApiError>;
    async fn preview_artifact(&self, artifact_id: &ArtifactId) -> Result<Vec<u8>, ApiError>;

    async fn list_knowledge_bases(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<Vec<KnowledgeBase>, ApiError>;
    async fn create_knowledge_base(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateKnowledgeBase,
    ) -> Result<KnowledgeBase, ApiError>;
    async fn update_knowledge_base(
        &self,
        knowledge_base_id: &KnowledgeBaseId,
        request: &UpdateKnowledgeBase,
    ) -> Result<KnowledgeBase, ApiError>;

    async fn list_schedules(
        &self,
        workspace_id: &WorkspaceId,
        include_archived: bool,
    ) -> Result<Vec<Schedule>, ApiError>;
    async fn create_schedule(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateSchedule,
    ) -> Result<Schedule, ApiError>;
    async fn update_schedule(
        &self,
        schedule_id: &ScheduleId,
        request: &UpdateSchedule,
    ) -> Result<Schedule, ApiError>;
    async fn archive_schedule(&self, schedule_id: &ScheduleId) -> Result<Schedule, ApiError>;
    async fn set_schedule_enabled(
        &self,
        schedule_id: &ScheduleId,
        enabled: bool,
    ) -> Result<Schedule, ApiError>;
    async fn run_schedule_now(&self, schedule_id: &ScheduleId) -> Result<Run, ApiError>;

    async fn list_tools(&self) -> Result<Vec<ToolManifest>, ApiError>;
    async fn update_tool(
        &self,
        tool_name: &str,
        request: &UpdateTool,
    ) -> Result<ToolManifest, ApiError>;
    async fn list_files(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<Vec<FileEntry>, ApiError>;
    async fn read_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<FileContents, ApiError>;
    async fn write_file(
        &self,
        workspace_id: &WorkspaceId,
        request: &WriteFile,
    ) -> Result<FileEntry, ApiError>;
    async fn delete_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<DeleteFileReceipt, ApiError>;
    async fn upload_file(
        &self,
        workspace_id: &WorkspaceId,
        filename: &str,
        target_dir: &str,
        overwrite: bool,
        media_type: &str,
        content: Vec<u8>,
    ) -> Result<FileEntry, ApiError>;
    async fn download_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<Vec<u8>, ApiError>;
    async fn download_workspace_archive(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<Vec<u8>, ApiError>;
}
