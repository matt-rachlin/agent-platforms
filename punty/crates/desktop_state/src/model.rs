use std::collections::BTreeMap;

use desktop_api::{
    AgentDefinition, AgentInstance, AgentInstanceId, Approval, ApprovalId, Artifact, ArtifactId,
    ArtifactState, Capabilities, ContextId, ContextManifest, DiscoveredModel, EventChainStatus,
    EventContract, EventEnvelope, ExecutionId, ExecutionJob, FileEntry, Health, InteractionMode,
    JsonObject, KnowledgeBase, KnowledgeBaseId, ModelEntry, ModelProvider, ReasoningEffort, Run,
    RunId, Schedule, ScheduleId, Task, TaskId, TeamInstance, TeamInstanceId, ToolManifest,
    Workspace, WorkspaceGitDiff, WorkspaceGitDiffQuery, WorkspaceGitStatus, WorkspaceId,
};
use serde::{Deserialize, Serialize};

use crate::action::{ActionId, ConfigPageId, DesktopAction, OperationIdentity, OperationKind};

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum ConnectionState {
    Offline,
    Connecting,
    Connected {
        run_id: Option<RunId>,
        sequence: u64,
    },
    Reconnecting {
        run_id: RunId,
        sequence: u64,
        attempt: u32,
    },
    Stale {
        run_id: RunId,
        sequence: u64,
        reason: String,
    },
    Failed {
        reason: String,
    },
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum TranscriptKind {
    OperatorMessage,
    AgentMessage,
    Task,
    Agent,
    Model,
    Tool,
    Execution,
    Approval,
    Artifact,
    File,
    ContextOrMemory,
    Run,
    System,
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct TranscriptEntry {
    pub kind: TranscriptKind,
    pub event: EventEnvelope,
}

impl TranscriptEntry {
    pub fn from_event(event: EventEnvelope) -> Self {
        let value = event.event_kind.as_str();
        let kind = match value {
            "turn.started" => TranscriptKind::OperatorMessage,
            "agent.message_sent" => TranscriptKind::AgentMessage,
            value if value.starts_with("task.") || value.starts_with("plan.") => {
                TranscriptKind::Task
            }
            value if value.starts_with("agent.") || value.starts_with("team.") => {
                TranscriptKind::Agent
            }
            value if value.starts_with("model.") => TranscriptKind::Model,
            value if value.starts_with("tool.") => TranscriptKind::Tool,
            value if value.starts_with("execution.") || value.starts_with("sandbox.") => {
                TranscriptKind::Execution
            }
            value if value.starts_with("approval.") || value.starts_with("policy.") => {
                TranscriptKind::Approval
            }
            value if value.starts_with("artifact.") => TranscriptKind::Artifact,
            value if value.starts_with("file.") => TranscriptKind::File,
            value
                if value.starts_with("context.")
                    || value.starts_with("memory.")
                    || value.starts_with("knowledge.") =>
            {
                TranscriptKind::ContextOrMemory
            }
            value
                if value.starts_with("run.")
                    || value.starts_with("turn.")
                    || value.starts_with("graph.")
                    || value.starts_with("checkpoint.") =>
            {
                TranscriptKind::Run
            }
            value
                if value.starts_with("workspace.")
                    || value.starts_with("session.")
                    || value.starts_with("worker.")
                    || value.starts_with("provider.")
                    || value.starts_with("system.") =>
            {
                TranscriptKind::System
            }
            _ => TranscriptKind::Unknown,
        };
        Self { kind, event }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum OpenResource {
    File {
        workspace_id: WorkspaceId,
        path: String,
    },
    Artifact(ArtifactId),
}

/// Bounded, presentation-safe content loaded through the Python control plane. HTML is retained
/// as source text and is never interpreted inside the GPUI process.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum ResourceContent {
    File {
        workspace_id: WorkspaceId,
        path: String,
        content: String,
        truncated: bool,
    },
    Artifact {
        artifact_id: ArtifactId,
        name: String,
        media_type: String,
        preview_text: Option<String>,
        size_bytes: u64,
        truncated: bool,
    },
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum PendingState {
    Dispatching,
    AwaitingCanonicalEvent,
    Failed { reason: String },
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct PendingAction {
    pub id: ActionId,
    pub operation: OperationIdentity,
    pub action: DesktopAction,
    pub state: PendingState,
}

impl PendingAction {
    pub fn failure_reason(&self) -> Option<&str> {
        match &self.state {
            PendingState::Failed { reason } => Some(reason),
            PendingState::Dispatching | PendingState::AwaitingCanonicalEvent => None,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct DispatchFailure {
    pub operation: OperationIdentity,
    pub reason: String,
}

#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TransferKind {
    FileUpload,
    FileDownload,
    WorkspaceArchive,
    ArtifactDownload,
}

/// Receipt emitted only after both the authoritative backend operation and the explicit local
/// source/destination effect have completed successfully.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct TransferRecord {
    pub kind: TransferKind,
    pub remote_target: String,
    pub local_path: String,
    pub bytes: u64,
}

/// Independently refreshable query projections. This is intentionally coarser than endpoint
/// identity: the desktop presents one selected workspace/run at a time and widgets need to know
/// whether a visible class is ready, unavailable, failed, or awaiting canonical reconciliation.
#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ResourceClass {
    Health,
    Capabilities,
    EventContract,
    Workspaces,
    Runs,
    Files,
    WorkspaceGit,
    Schedules,
    KnowledgeBases,
    Tasks,
    Agents,
    Teams,
    AgentDefinitions,
    Approvals,
    Artifacts,
    ArtifactStates,
    Contexts,
    Executions,
    Models,
    ModelDiscovery,
    ModelHealth,
    ModelLeases,
    ModelProviders,
    Tools,
    Memory,
    CanonicalEvents,
    EventChain,
    Transfers,
}

impl ResourceClass {
    /// Resource classes whose query projections may have changed after a canonical event.
    pub fn impacted_by_event(event_kind: &str) -> Vec<Self> {
        let mut values = Vec::new();
        let mut push = |value| {
            if !values.contains(&value) {
                values.push(value);
            }
        };
        // Any accepted event advances the run chain beyond the last explicit verification.
        push(Self::EventChain);
        if event_kind.starts_with("workspace.") {
            push(Self::Workspaces);
        }
        if event_kind.starts_with("run.") {
            push(Self::Runs);
        }
        if event_kind.starts_with("turn.")
            || event_kind.starts_with("graph.")
            || event_kind.starts_with("checkpoint.")
            || event_kind == "model.usage_recorded"
        {
            push(Self::Runs);
        }
        if event_kind.starts_with("task.") || event_kind.starts_with("plan.") {
            push(Self::Tasks);
        }
        if event_kind.starts_with("agent.definition_")
            || event_kind.starts_with("agent.version_")
            || matches!(
                event_kind,
                "agent.promoted"
                    | "agent.deprecated"
                    | "agent.proposed"
                    | "agent.validated"
                    | "agent.rejected"
            )
        {
            push(Self::AgentDefinitions);
        }
        if event_kind.starts_with("agent.instance_") {
            push(Self::Agents);
        }
        if event_kind.starts_with("team.") {
            push(Self::Teams);
        }
        if event_kind.starts_with("approval.") {
            push(Self::Approvals);
        }
        if event_kind == "tool.approval_required" {
            push(Self::Approvals);
        }
        if event_kind.starts_with("artifact.") {
            push(Self::Artifacts);
            if event_kind == "artifact.state_committed"
                || event_kind == "artifact.interaction_recorded"
            {
                push(Self::ArtifactStates);
            }
        }
        if event_kind.starts_with("context.") {
            push(Self::Contexts);
        }
        if event_kind.starts_with("execution.") || event_kind.starts_with("sandbox.") {
            push(Self::Executions);
        }
        if event_kind == "file.changed" {
            push(Self::Files);
            push(Self::WorkspaceGit);
        }
        if event_kind == "model.health_changed" {
            push(Self::Models);
            push(Self::ModelHealth);
        }
        if matches!(
            event_kind,
            "model.request_started"
                | "model.request_completed"
                | "model.request_failed"
                | "model.request_cancelled"
        ) {
            push(Self::ModelLeases);
        }
        if event_kind == "provider.health_changed" {
            push(Self::ModelProviders);
            push(Self::Models);
            push(Self::ModelHealth);
        }
        if event_kind.starts_with("knowledge.") {
            push(Self::KnowledgeBases);
        }
        if event_kind.starts_with("memory.") {
            push(Self::Memory);
        }
        if event_kind.starts_with("worker.") || event_kind.starts_with("system.") {
            push(Self::Health);
        }
        if event_kind.starts_with("system.") {
            push(Self::Capabilities);
        }
        values
    }
}

impl OperationKind {
    /// Primary query projection affected by this operation. Pending/failed transitions use this
    /// mapping so loading and failure reasons cannot silently disappear from resource surfaces.
    pub const fn resource_class(self) -> Option<ResourceClass> {
        match self {
            Self::CreateWorkspace | Self::UpdateWorkspace | Self::ArchiveWorkspace => {
                Some(ResourceClass::Workspaces)
            }
            Self::SelectWorkspace => Some(ResourceClass::Runs),
            Self::CreateRun | Self::SelectRun | Self::CancelRun | Self::UpdateInference => {
                Some(ResourceClass::Runs)
            }
            Self::SelectAgent => Some(ResourceClass::Agents),
            Self::SendMessage => Some(ResourceClass::CanonicalEvents),
            Self::DecideApproval => Some(ResourceClass::Approvals),
            Self::CreateTask | Self::UpdateTask | Self::DeleteTask => Some(ResourceClass::Tasks),
            Self::CreateAgentDefinition
            | Self::ReplaceAgentDefinition
            | Self::RetireAgentDefinition
            | Self::LoadAgentDefinition => Some(ResourceClass::AgentDefinitions),
            Self::SetToolEnabled => Some(ResourceClass::Tools),
            Self::CreateSchedule
            | Self::UpdateSchedule
            | Self::ArchiveSchedule
            | Self::SetScheduleEnabled
            | Self::RunScheduleNow => Some(ResourceClass::Schedules),
            Self::CreateKnowledgeBase | Self::UpdateKnowledgeBase => {
                Some(ResourceClass::KnowledgeBases)
            }
            Self::LoadWorkspaceGit => Some(ResourceClass::WorkspaceGit),
            Self::VerifyEventChain => Some(ResourceClass::EventChain),
            Self::OpenFile | Self::WriteFile | Self::DeleteFile => Some(ResourceClass::Files),
            Self::UploadFile
            | Self::DownloadFile
            | Self::ExportWorkspaceArchive
            | Self::DownloadArtifact => Some(ResourceClass::Transfers),
            Self::OpenArtifact | Self::CreateArtifact => Some(ResourceClass::Artifacts),
            Self::LoadArtifactState | Self::UpdateArtifactState | Self::CommitArtifactState => {
                Some(ResourceClass::ArtifactStates)
            }
            Self::DiscoverModels => Some(ResourceClass::ModelDiscovery),
            Self::RegisterModel | Self::UpdateModel | Self::RemoveModel | Self::RefreshModel => {
                Some(ResourceClass::Models)
            }
            Self::LoadModelHealth => Some(ResourceClass::ModelHealth),
            Self::LoadModelLeases => Some(ResourceClass::ModelLeases),
            Self::CloseResource
            | Self::UpdateTurnPreferences
            | Self::SwitchConfigPage
            | Self::UpdateLocalPreferences => None,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum ResourceState {
    Loading,
    Ready,
    Unavailable { reason: String },
    Failed { reason: String },
    Stale { reason: String },
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum TopologyEdgeKind {
    Parent,
    TeamMembership,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct TopologyEdge {
    pub from: AgentInstanceId,
    pub to: AgentInstanceId,
    pub kind: TopologyEdgeKind,
    pub team_id: Option<TeamInstanceId>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct TopologySnapshot {
    pub agents: Vec<AgentInstance>,
    pub teams: Vec<TeamInstance>,
    pub edges: Vec<TopologyEdge>,
}

/// Shared defaults used to construct the next operator turn. The canonical run route remains on
/// `Run`; these values are presentation state only. A missing override/effort is the Auto choice.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct InferencePreferences {
    pub mode: InteractionMode,
    pub model_profile_override: Option<String>,
    pub reasoning_effort: Option<ReasoningEffort>,
}

impl Default for InferencePreferences {
    fn default() -> Self {
        Self {
            mode: InteractionMode::Discuss,
            model_profile_override: None,
            reasoning_effort: None,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct LocalPreferences {
    pub endpoint: String,
    pub theme_id: String,
    pub layout_id: String,
    pub density_id: String,
    pub notifications_enabled: bool,
    pub log_level: String,
}

impl Default for LocalPreferences {
    fn default() -> Self {
        Self {
            endpoint: "http://127.0.0.1:8000".to_owned(),
            theme_id: "red-pencil-light".to_owned(),
            layout_id: "default-workbench".to_owned(),
            density_id: "compact".to_owned(),
            notifications_enabled: true,
            log_level: "info".to_owned(),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DesktopReadModel {
    pub revision: u64,
    pub connection: ConnectionState,
    pub health: Option<Health>,
    pub capabilities: Option<Capabilities>,
    pub event_contract: Option<EventContract>,
    #[serde(default)]
    pub event_chain_statuses: BTreeMap<RunId, EventChainStatus>,
    pub workspaces: BTreeMap<WorkspaceId, Workspace>,
    pub runs: BTreeMap<RunId, Run>,
    pub tasks: BTreeMap<TaskId, Task>,
    pub agents: BTreeMap<AgentInstanceId, AgentInstance>,
    pub teams: BTreeMap<TeamInstanceId, TeamInstance>,
    pub agent_definitions: Vec<AgentDefinition>,
    pub approvals: BTreeMap<ApprovalId, Approval>,
    pub artifacts: BTreeMap<ArtifactId, Artifact>,
    pub artifact_states: BTreeMap<ArtifactId, ArtifactState>,
    pub contexts: BTreeMap<ContextId, ContextManifest>,
    pub executions: BTreeMap<ExecutionId, ExecutionJob>,
    pub models: Vec<ModelEntry>,
    pub model_providers: BTreeMap<String, ModelProvider>,
    pub discovered_models: BTreeMap<String, Vec<DiscoveredModel>>,
    #[serde(default)]
    pub model_health: Vec<JsonObject>,
    #[serde(default)]
    pub model_leases: Option<JsonObject>,
    pub schedules: BTreeMap<ScheduleId, Schedule>,
    pub knowledge_bases: BTreeMap<KnowledgeBaseId, KnowledgeBase>,
    pub tools: BTreeMap<String, ToolManifest>,
    pub workspace_files: BTreeMap<WorkspaceId, Vec<FileEntry>>,
    pub workspace_git_statuses: BTreeMap<WorkspaceId, WorkspaceGitStatus>,
    pub workspace_git_diffs:
        BTreeMap<WorkspaceId, BTreeMap<WorkspaceGitDiffQuery, WorkspaceGitDiff>>,
    pub workspace_git_diff_query_by_workspace: BTreeMap<WorkspaceId, WorkspaceGitDiffQuery>,
    pub transcripts: BTreeMap<RunId, Vec<TranscriptEntry>>,
    pub selected_workspace_id: Option<WorkspaceId>,
    pub selected_run_id: Option<RunId>,
    pub active_agent_by_run: BTreeMap<RunId, AgentInstanceId>,
    pub inference_preferences_by_run: BTreeMap<RunId, InferencePreferences>,
    pub local_preferences: LocalPreferences,
    pub open_resource: Option<OpenResource>,
    pub resource_content: Option<ResourceContent>,
    pub active_config_page: ConfigPageId,
    pub pending_actions: BTreeMap<ActionId, PendingAction>,
    #[serde(default)]
    pub latest_dispatch_failure: Option<DispatchFailure>,
    #[serde(default)]
    pub resource_states: BTreeMap<ResourceClass, ResourceState>,
    #[serde(default)]
    pub last_transfer: Option<TransferRecord>,
}

impl Default for DesktopReadModel {
    fn default() -> Self {
        Self {
            revision: 0,
            connection: ConnectionState::Offline,
            health: None,
            capabilities: None,
            event_contract: None,
            event_chain_statuses: BTreeMap::new(),
            workspaces: BTreeMap::new(),
            runs: BTreeMap::new(),
            tasks: BTreeMap::new(),
            agents: BTreeMap::new(),
            teams: BTreeMap::new(),
            agent_definitions: Vec::new(),
            approvals: BTreeMap::new(),
            artifacts: BTreeMap::new(),
            artifact_states: BTreeMap::new(),
            contexts: BTreeMap::new(),
            executions: BTreeMap::new(),
            models: Vec::new(),
            model_providers: BTreeMap::new(),
            discovered_models: BTreeMap::new(),
            model_health: Vec::new(),
            model_leases: None,
            schedules: BTreeMap::new(),
            knowledge_bases: BTreeMap::new(),
            tools: BTreeMap::new(),
            workspace_files: BTreeMap::new(),
            workspace_git_statuses: BTreeMap::new(),
            workspace_git_diffs: BTreeMap::new(),
            workspace_git_diff_query_by_workspace: BTreeMap::new(),
            transcripts: BTreeMap::new(),
            selected_workspace_id: None,
            selected_run_id: None,
            active_agent_by_run: BTreeMap::new(),
            inference_preferences_by_run: BTreeMap::new(),
            local_preferences: LocalPreferences::default(),
            open_resource: None,
            resource_content: None,
            active_config_page: ConfigPageId::from("tools"),
            pending_actions: BTreeMap::new(),
            latest_dispatch_failure: None,
            resource_states: BTreeMap::new(),
            last_transfer: None,
        }
    }
}

impl DesktopReadModel {
    pub fn resource_state(&self, class: ResourceClass) -> Option<&ResourceState> {
        self.resource_states.get(&class)
    }

    pub fn selected_workspace(&self) -> Option<&Workspace> {
        self.selected_workspace_id
            .as_ref()
            .and_then(|id| self.workspaces.get(id))
    }

    pub fn selected_run(&self) -> Option<&Run> {
        self.selected_run_id
            .as_ref()
            .and_then(|id| self.runs.get(id))
    }

    pub fn selected_agent(&self) -> Option<&AgentInstance> {
        let run_id = self.selected_run_id.as_ref()?;
        self.active_agent_by_run
            .get(run_id)
            .and_then(|id| self.agents.get(id))
    }

    pub fn agent_definitions(&self) -> &[AgentDefinition] {
        &self.agent_definitions
    }

    pub fn inference_preferences_for_run(&self, run_id: &RunId) -> InferencePreferences {
        self.inference_preferences_by_run
            .get(run_id)
            .cloned()
            .unwrap_or_default()
    }

    pub fn inference_preferences_for_selected_run(&self) -> InferencePreferences {
        self.selected_run_id
            .as_ref()
            .map_or_else(InferencePreferences::default, |run_id| {
                self.inference_preferences_for_run(run_id)
            })
    }

    pub fn runs_for_selected_workspace(&self) -> Vec<&Run> {
        let Some(workspace_id) = self.selected_workspace_id.as_ref() else {
            return Vec::new();
        };
        let mut values: Vec<_> = self
            .runs
            .values()
            .filter(|run| &run.workspace_id == workspace_id)
            .collect();
        values.sort_by(|left, right| right.updated_at.cmp(&left.updated_at));
        values
    }

    pub fn tasks_for_selected_run(&self) -> Vec<&Task> {
        let Some(run_id) = self.selected_run_id.as_ref() else {
            return Vec::new();
        };
        let mut values: Vec<_> = self
            .tasks
            .values()
            .filter(|task| &task.run_id == run_id)
            .collect();
        values.sort_by_key(|task| task.ordinal);
        values
    }

    pub fn agents_for_selected_run(&self) -> Vec<&AgentInstance> {
        let Some(run_id) = self.selected_run_id.as_ref() else {
            return Vec::new();
        };
        let mut values: Vec<_> = self
            .agents
            .values()
            .filter(|agent| &agent.run_id == run_id)
            .collect();
        values.sort_by(|left, right| left.created_at.cmp(&right.created_at));
        values
    }

    pub fn files_for_selected_workspace(&self) -> &[FileEntry] {
        self.selected_workspace_id
            .as_ref()
            .and_then(|workspace_id| self.workspace_files.get(workspace_id))
            .map(Vec::as_slice)
            .unwrap_or_default()
    }

    pub fn git_status_for_workspace(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Option<&WorkspaceGitStatus> {
        self.workspace_git_statuses.get(workspace_id)
    }

    pub fn git_diff_for_workspace(
        &self,
        workspace_id: &WorkspaceId,
        query: &WorkspaceGitDiffQuery,
    ) -> Option<&WorkspaceGitDiff> {
        self.workspace_git_diffs
            .get(workspace_id)
            .and_then(|values| values.get(query))
    }

    pub fn git_diff_query_for_workspace(
        &self,
        workspace_id: &WorkspaceId,
    ) -> WorkspaceGitDiffQuery {
        self.workspace_git_diff_query_by_workspace
            .get(workspace_id)
            .cloned()
            .unwrap_or_default()
    }

    pub fn git_status_for_selected_workspace(&self) -> Option<&WorkspaceGitStatus> {
        self.selected_workspace_id
            .as_ref()
            .and_then(|workspace_id| self.git_status_for_workspace(workspace_id))
    }

    pub fn git_diff_for_selected_workspace(&self) -> Option<&WorkspaceGitDiff> {
        let workspace_id = self.selected_workspace_id.as_ref()?;
        let values = self.workspace_git_diffs.get(workspace_id)?;
        if let Some(query) = self.workspace_git_diff_query_by_workspace.get(workspace_id) {
            values.get(query)
        } else {
            values.get(&WorkspaceGitDiffQuery::default())
        }
    }

    pub fn transcript_for_selected_run(&self) -> &[TranscriptEntry] {
        self.selected_run_id
            .as_ref()
            .and_then(|run_id| self.transcripts.get(run_id))
            .map(Vec::as_slice)
            .unwrap_or_default()
    }

    pub fn pending_approvals_for_selected_run(&self) -> Vec<&Approval> {
        let Some(run_id) = self.selected_run_id.as_ref() else {
            return Vec::new();
        };
        self.approvals
            .values()
            .filter(|item| &item.run_id == run_id && item.state.as_str() == "pending")
            .collect()
    }

    pub fn topology_for_selected_run(&self) -> TopologySnapshot {
        let Some(run_id) = self.selected_run_id.as_ref() else {
            return TopologySnapshot {
                agents: Vec::new(),
                teams: Vec::new(),
                edges: Vec::new(),
            };
        };
        let agents: Vec<_> = self
            .agents
            .values()
            .filter(|agent| &agent.run_id == run_id)
            .cloned()
            .collect();
        let teams: Vec<_> = self
            .teams
            .values()
            .filter(|team| &team.run_id == run_id)
            .cloned()
            .collect();
        let mut edges = Vec::new();
        for agent in &agents {
            if let Some(parent) = &agent.parent_agent_instance_id {
                edges.push(TopologyEdge {
                    from: parent.clone(),
                    to: agent.id.clone(),
                    kind: TopologyEdgeKind::Parent,
                    team_id: None,
                });
            }
        }
        for team in &teams {
            if let Some(root) = &team.root_agent_instance_id {
                for member in &team.member_ids {
                    if member != root {
                        edges.push(TopologyEdge {
                            from: root.clone(),
                            to: member.clone(),
                            kind: TopologyEdgeKind::TeamMembership,
                            team_id: Some(team.id.clone()),
                        });
                    }
                }
            }
        }
        TopologySnapshot {
            agents,
            teams,
            edges,
        }
    }
}
