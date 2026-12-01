use std::collections::BTreeMap;
use std::sync::{RwLock, RwLockReadGuard, RwLockWriteGuard};

use desktop_api::{
    AgentDefinition, AgentInstance, Approval, Artifact, ArtifactState, Capabilities,
    ContextManifest, DiscoveredModel, EventChainStatus, EventContract, EventEnvelope, ExecutionJob,
    FileEntry, Health, JsonObject, KnowledgeBase, ModelEntry, ModelProvider, Run, RunId, Schedule,
    Task, TeamInstance, ToolManifest, Workspace, WorkspaceGitDiff, WorkspaceGitStatus, WorkspaceId,
};
use serde_json::Value;
use thiserror::Error;

use crate::action::{ActionId, DesktopAction, OperationIdentity};
use crate::event_log::{EventLogError, IngestOutcome, RunEventLog};
use crate::model::{
    ConnectionState, DesktopReadModel, DispatchFailure, OpenResource, PendingAction, PendingState,
    ResourceClass, ResourceContent, ResourceState, TranscriptEntry, TransferRecord,
};

#[derive(Clone, Debug)]
pub enum StateUpdate {
    Connection(ConnectionState),
    HealthLoaded(Health),
    CapabilitiesLoaded(Capabilities),
    EventContractLoaded(EventContract),
    EventChainStatusLoaded {
        run_id: RunId,
        value: EventChainStatus,
    },
    WorkspacesLoaded(Vec<Workspace>),
    WorkspaceLoaded(Workspace),
    RunsLoaded {
        workspace_id: WorkspaceId,
        values: Vec<Run>,
    },
    TasksLoaded {
        run_id: RunId,
        values: Vec<Task>,
    },
    AgentsLoaded {
        run_id: RunId,
        values: Vec<AgentInstance>,
    },
    TeamsLoaded {
        run_id: RunId,
        values: Vec<TeamInstance>,
    },
    AgentDefinitionsLoaded(Vec<AgentDefinition>),
    AgentDefinitionLoaded(Box<AgentDefinition>),
    ApprovalsLoaded(Vec<Approval>),
    ArtifactsLoaded(Vec<Artifact>),
    ArtifactStateLoaded(ArtifactState),
    ContextsLoaded {
        run_id: RunId,
        values: Vec<ContextManifest>,
    },
    ExecutionsLoaded {
        run_id: RunId,
        values: Vec<ExecutionJob>,
    },
    ModelsLoaded(Vec<ModelEntry>),
    ModelLoaded(ModelEntry),
    ModelRemoved {
        provider: String,
        model: String,
    },
    ModelProvidersLoaded(Vec<ModelProvider>),
    DiscoveredModelsLoaded {
        provider: String,
        values: Vec<DiscoveredModel>,
    },
    ModelHealthLoaded(Vec<JsonObject>),
    ModelLeasesLoaded(JsonObject),
    SchedulesLoaded {
        workspace_id: WorkspaceId,
        values: Vec<Schedule>,
    },
    KnowledgeBasesLoaded {
        workspace_id: WorkspaceId,
        values: Vec<KnowledgeBase>,
    },
    ToolsLoaded(Vec<ToolManifest>),
    FilesLoaded {
        workspace_id: WorkspaceId,
        values: Vec<FileEntry>,
    },
    FileEntryLoaded {
        workspace_id: WorkspaceId,
        value: FileEntry,
    },
    FileDeleted {
        workspace_id: WorkspaceId,
        path: String,
    },
    ArtifactLoaded(Artifact),
    TransferCompleted(TransferRecord),
    WorkspaceGitStatusLoaded(WorkspaceGitStatus),
    WorkspaceGitDiffLoaded(WorkspaceGitDiff),
    ResourceLoaded(ResourceContent),
    LocalPreferencesLoaded(crate::LocalPreferences),
    CanonicalEvent(Box<EventEnvelope>),
    ActionPending {
        id: ActionId,
        action: DesktopAction,
    },
    ActionAwaitingEvent(ActionId),
    ActionFailed {
        id: ActionId,
        reason: String,
    },
    ActionFinished(ActionId),
    DispatchFailed {
        operation: OperationIdentity,
        reason: String,
    },
    ResourceStateChanged {
        class: ResourceClass,
        state: ResourceState,
    },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum ApplyOutcome {
    Updated,
    Event(IngestOutcome),
    Ignored,
}

#[derive(Debug, Error)]
pub enum StoreError {
    #[error("desktop state lock was poisoned")]
    Poisoned,
    #[error(transparent)]
    Event(#[from] EventLogError),
}

struct StoreInner {
    model: DesktopReadModel,
    event_logs: BTreeMap<RunId, RunEventLog>,
}

pub struct DesktopStore {
    inner: RwLock<StoreInner>,
}

impl std::fmt::Debug for DesktopStore {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("DesktopStore")
            .finish_non_exhaustive()
    }
}

impl Default for DesktopStore {
    fn default() -> Self {
        Self::new(DesktopReadModel::default())
    }
}

impl DesktopStore {
    pub fn new(model: DesktopReadModel) -> Self {
        Self {
            inner: RwLock::new(StoreInner {
                model,
                event_logs: BTreeMap::new(),
            }),
        }
    }

    fn read(&self) -> Result<RwLockReadGuard<'_, StoreInner>, StoreError> {
        self.inner.read().map_err(|_| StoreError::Poisoned)
    }

    fn write(&self) -> Result<RwLockWriteGuard<'_, StoreInner>, StoreError> {
        self.inner.write().map_err(|_| StoreError::Poisoned)
    }

    /// Returns an immutable point-in-time value suitable for passing to shell/widgets.
    pub fn snapshot(&self) -> Result<DesktopReadModel, StoreError> {
        Ok(self.read()?.model.clone())
    }

    pub fn event_cursor(&self, run_id: &RunId) -> Result<u64, StoreError> {
        Ok(self
            .read()?
            .event_logs
            .get(run_id)
            .map_or(0, RunEventLog::cursor))
    }

    /// Applies presentation-only actions immediately. Commands remain effects and are merely
    /// represented as pending until the coordinator supplies server responses/events.
    pub fn apply_local_action(&self, action: &DesktopAction) -> Result<ApplyOutcome, StoreError> {
        let mut inner = self.write()?;
        let changed = match action {
            DesktopAction::SelectWorkspace { workspace_id } => {
                inner.model.selected_workspace_id = Some(workspace_id.clone());
                if inner
                    .model
                    .selected_run_id
                    .as_ref()
                    .and_then(|id| inner.model.runs.get(id))
                    .is_none_or(|run| &run.workspace_id != workspace_id)
                {
                    inner.model.selected_run_id = None;
                }
                true
            }
            DesktopAction::SelectRun { run_id } => {
                inner.model.selected_run_id = Some(run_id.clone());
                if let Some(run) = inner.model.runs.get(run_id) {
                    inner.model.selected_workspace_id = Some(run.workspace_id.clone());
                }
                true
            }
            DesktopAction::SelectAgent {
                run_id,
                agent_instance_id,
            } => {
                inner
                    .model
                    .active_agent_by_run
                    .insert(run_id.clone(), agent_instance_id.clone());
                true
            }
            DesktopAction::OpenFile { workspace_id, path } => {
                inner.model.open_resource = Some(OpenResource::File {
                    workspace_id: workspace_id.clone(),
                    path: path.clone(),
                });
                inner.model.resource_content = None;
                true
            }
            DesktopAction::OpenArtifact { artifact_id } => {
                inner.model.open_resource = Some(OpenResource::Artifact(artifact_id.clone()));
                inner.model.resource_content = None;
                true
            }
            DesktopAction::CloseResource => {
                inner.model.open_resource = None;
                inner.model.resource_content = None;
                true
            }
            DesktopAction::LoadWorkspaceGit {
                workspace_id,
                diff_query,
            } => {
                inner
                    .model
                    .workspace_git_diff_query_by_workspace
                    .insert(workspace_id.clone(), diff_query.clone())
                    .as_ref()
                    != Some(diff_query)
            }
            DesktopAction::UpdateTurnPreferences {
                run_id,
                mode,
                model_profile_override,
                reasoning_effort,
            } => {
                if mode.is_none() && model_profile_override.is_none() && reasoning_effort.is_none()
                {
                    false
                } else {
                    let preferences = inner
                        .model
                        .inference_preferences_by_run
                        .entry(run_id.clone())
                        .or_default();
                    if let Some(mode) = mode {
                        preferences.mode = mode.clone();
                    }
                    if let Some(value) = model_profile_override {
                        preferences.model_profile_override = value.clone();
                    }
                    if let Some(value) = reasoning_effort {
                        preferences.reasoning_effort = value.clone();
                    }
                    true
                }
            }
            DesktopAction::SwitchConfigPage { page_id } => {
                inner.model.active_config_page = page_id.clone();
                true
            }
            _ => false,
        };
        if changed {
            bump_revision(&mut inner.model);
            Ok(ApplyOutcome::Updated)
        } else {
            Ok(ApplyOutcome::Ignored)
        }
    }

    pub fn apply(&self, update: StateUpdate) -> Result<ApplyOutcome, StoreError> {
        let mut inner = self.write()?;
        let outcome = match update {
            StateUpdate::Connection(value) => {
                inner.model.connection = value;
                ApplyOutcome::Updated
            }
            StateUpdate::HealthLoaded(value) => {
                inner.model.health = Some(value);
                mark_ready(&mut inner.model, ResourceClass::Health);
                ApplyOutcome::Updated
            }
            StateUpdate::CapabilitiesLoaded(value) => {
                inner.model.capabilities = Some(value);
                mark_ready(&mut inner.model, ResourceClass::Capabilities);
                ApplyOutcome::Updated
            }
            StateUpdate::EventContractLoaded(value) => {
                inner.model.event_contract = Some(value);
                mark_ready(&mut inner.model, ResourceClass::EventContract);
                ApplyOutcome::Updated
            }
            StateUpdate::EventChainStatusLoaded { run_id, value } => {
                inner.model.event_chain_statuses.insert(run_id, value);
                mark_ready(&mut inner.model, ResourceClass::EventChain);
                ApplyOutcome::Updated
            }
            StateUpdate::WorkspacesLoaded(values) => {
                inner.model.workspaces = values
                    .into_iter()
                    .map(|value| (value.id.clone(), value))
                    .collect();
                mark_ready(&mut inner.model, ResourceClass::Workspaces);
                ApplyOutcome::Updated
            }
            StateUpdate::WorkspaceLoaded(value) => {
                inner.model.workspaces.insert(value.id.clone(), value);
                mark_ready(&mut inner.model, ResourceClass::Workspaces);
                ApplyOutcome::Updated
            }
            StateUpdate::RunsLoaded {
                workspace_id,
                values,
            } => {
                inner
                    .model
                    .runs
                    .retain(|_, value| value.workspace_id != workspace_id);
                inner
                    .model
                    .runs
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::Runs);
                ApplyOutcome::Updated
            }
            StateUpdate::TasksLoaded { run_id, values } => {
                inner.model.tasks.retain(|_, value| value.run_id != run_id);
                inner
                    .model
                    .tasks
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::Tasks);
                ApplyOutcome::Updated
            }
            StateUpdate::AgentsLoaded { run_id, values } => {
                inner.model.agents.retain(|_, value| value.run_id != run_id);
                inner
                    .model
                    .agents
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::Agents);
                ApplyOutcome::Updated
            }
            StateUpdate::TeamsLoaded { run_id, values } => {
                inner.model.teams.retain(|_, value| value.run_id != run_id);
                inner
                    .model
                    .teams
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::Teams);
                ApplyOutcome::Updated
            }
            StateUpdate::AgentDefinitionsLoaded(values) => {
                inner.model.agent_definitions = values;
                mark_ready(&mut inner.model, ResourceClass::AgentDefinitions);
                ApplyOutcome::Updated
            }
            StateUpdate::AgentDefinitionLoaded(value) => {
                if let Some(id) = value.id.as_ref() {
                    inner
                        .model
                        .agent_definitions
                        .retain(|current| current.id.as_ref() != Some(id));
                }
                inner.model.agent_definitions.push(*value);
                mark_ready(&mut inner.model, ResourceClass::AgentDefinitions);
                ApplyOutcome::Updated
            }
            StateUpdate::ApprovalsLoaded(values) => {
                inner.model.approvals = values
                    .into_iter()
                    .map(|value| (value.id.clone(), value))
                    .collect();
                mark_ready(&mut inner.model, ResourceClass::Approvals);
                ApplyOutcome::Updated
            }
            StateUpdate::ArtifactsLoaded(values) => {
                inner.model.artifacts = values
                    .into_iter()
                    .map(|value| (value.id.clone(), value))
                    .collect();
                mark_ready(&mut inner.model, ResourceClass::Artifacts);
                ApplyOutcome::Updated
            }
            StateUpdate::ArtifactStateLoaded(value) => {
                inner
                    .model
                    .artifact_states
                    .insert(value.artifact_id.clone(), value);
                mark_ready(&mut inner.model, ResourceClass::ArtifactStates);
                ApplyOutcome::Updated
            }
            StateUpdate::ContextsLoaded { run_id, values } => {
                inner
                    .model
                    .contexts
                    .retain(|_, value| value.run_id != run_id);
                inner.model.contexts.extend(
                    values
                        .into_iter()
                        .map(|value| (value.context_id.clone(), value)),
                );
                mark_ready(&mut inner.model, ResourceClass::Contexts);
                ApplyOutcome::Updated
            }
            StateUpdate::ExecutionsLoaded { run_id, values } => {
                inner
                    .model
                    .executions
                    .retain(|_, value| value.run_id != run_id);
                inner
                    .model
                    .executions
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::Executions);
                ApplyOutcome::Updated
            }
            StateUpdate::ModelsLoaded(values) => {
                inner.model.models = values;
                mark_ready(&mut inner.model, ResourceClass::Models);
                ApplyOutcome::Updated
            }
            StateUpdate::ModelLoaded(value) => {
                inner.model.models.retain(|current| {
                    current.provider != value.provider || current.model != value.model
                });
                inner.model.models.push(value);
                inner.model.models.sort_by(|left, right| {
                    (&left.provider, &left.model).cmp(&(&right.provider, &right.model))
                });
                mark_ready(&mut inner.model, ResourceClass::Models);
                ApplyOutcome::Updated
            }
            StateUpdate::ModelRemoved { provider, model } => {
                inner
                    .model
                    .models
                    .retain(|value| value.provider != provider || value.model != model);
                mark_ready(&mut inner.model, ResourceClass::Models);
                ApplyOutcome::Updated
            }
            StateUpdate::ModelProvidersLoaded(values) => {
                inner.model.model_providers = values
                    .into_iter()
                    .map(|value| (value.id.clone(), value))
                    .collect();
                mark_ready(&mut inner.model, ResourceClass::ModelProviders);
                ApplyOutcome::Updated
            }
            StateUpdate::DiscoveredModelsLoaded { provider, values } => {
                inner.model.discovered_models.insert(provider, values);
                mark_ready(&mut inner.model, ResourceClass::ModelDiscovery);
                ApplyOutcome::Updated
            }
            StateUpdate::ModelHealthLoaded(values) => {
                inner.model.model_health = values;
                mark_ready(&mut inner.model, ResourceClass::ModelHealth);
                ApplyOutcome::Updated
            }
            StateUpdate::ModelLeasesLoaded(value) => {
                inner.model.model_leases = Some(value);
                mark_ready(&mut inner.model, ResourceClass::ModelLeases);
                ApplyOutcome::Updated
            }
            StateUpdate::SchedulesLoaded {
                workspace_id,
                values,
            } => {
                inner
                    .model
                    .schedules
                    .retain(|_, value| value.workspace_id != workspace_id);
                inner
                    .model
                    .schedules
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::Schedules);
                ApplyOutcome::Updated
            }
            StateUpdate::KnowledgeBasesLoaded {
                workspace_id,
                values,
            } => {
                inner
                    .model
                    .knowledge_bases
                    .retain(|_, value| value.workspace_id != workspace_id);
                inner
                    .model
                    .knowledge_bases
                    .extend(values.into_iter().map(|value| (value.id.clone(), value)));
                mark_ready(&mut inner.model, ResourceClass::KnowledgeBases);
                ApplyOutcome::Updated
            }
            StateUpdate::ToolsLoaded(values) => {
                inner.model.tools = values
                    .into_iter()
                    .map(|value| (value.name.clone(), value))
                    .collect();
                mark_ready(&mut inner.model, ResourceClass::Tools);
                ApplyOutcome::Updated
            }
            StateUpdate::FilesLoaded {
                workspace_id,
                values,
            } => {
                inner.model.workspace_files.insert(workspace_id, values);
                mark_ready(&mut inner.model, ResourceClass::Files);
                ApplyOutcome::Updated
            }
            StateUpdate::FileEntryLoaded {
                workspace_id,
                value,
            } => {
                let files = inner.model.workspace_files.entry(workspace_id).or_default();
                files.retain(|current| current.path != value.path);
                files.push(value);
                files.sort_by(|left, right| left.path.cmp(&right.path));
                mark_ready(&mut inner.model, ResourceClass::Files);
                ApplyOutcome::Updated
            }
            StateUpdate::FileDeleted { workspace_id, path } => {
                if let Some(files) = inner.model.workspace_files.get_mut(&workspace_id) {
                    files.retain(|value| value.path != path);
                }
                if matches!(
                    &inner.model.open_resource,
                    Some(OpenResource::File {
                        workspace_id: open_workspace,
                        path: open_path,
                    }) if open_workspace == &workspace_id && open_path == &path
                ) {
                    inner.model.open_resource = None;
                    inner.model.resource_content = None;
                }
                mark_ready(&mut inner.model, ResourceClass::Files);
                ApplyOutcome::Updated
            }
            StateUpdate::ArtifactLoaded(value) => {
                inner.model.artifacts.insert(value.id.clone(), value);
                mark_ready(&mut inner.model, ResourceClass::Artifacts);
                ApplyOutcome::Updated
            }
            StateUpdate::TransferCompleted(value) => {
                inner.model.last_transfer = Some(value);
                mark_ready(&mut inner.model, ResourceClass::Transfers);
                ApplyOutcome::Updated
            }
            StateUpdate::WorkspaceGitStatusLoaded(value) => {
                inner
                    .model
                    .workspace_git_statuses
                    .insert(value.workspace_id.clone(), value);
                mark_ready(&mut inner.model, ResourceClass::WorkspaceGit);
                ApplyOutcome::Updated
            }
            StateUpdate::WorkspaceGitDiffLoaded(value) => {
                let workspace_id = value.workspace_id.clone();
                let query = value.query();
                inner
                    .model
                    .workspace_git_diffs
                    .entry(workspace_id.clone())
                    .or_default()
                    .insert(query.clone(), value);
                inner
                    .model
                    .workspace_git_diff_query_by_workspace
                    .insert(workspace_id, query);
                mark_ready(&mut inner.model, ResourceClass::WorkspaceGit);
                ApplyOutcome::Updated
            }
            StateUpdate::ResourceLoaded(value) => {
                let matches_selection = match (&inner.model.open_resource, &value) {
                    (
                        Some(OpenResource::File { workspace_id, path }),
                        ResourceContent::File {
                            workspace_id: loaded_workspace,
                            path: loaded_path,
                            ..
                        },
                    ) => workspace_id == loaded_workspace && path == loaded_path,
                    (
                        Some(OpenResource::Artifact(artifact_id)),
                        ResourceContent::Artifact {
                            artifact_id: loaded_artifact,
                            ..
                        },
                    ) => artifact_id == loaded_artifact,
                    _ => false,
                };
                if matches_selection {
                    let class = match &value {
                        ResourceContent::File { .. } => ResourceClass::Files,
                        ResourceContent::Artifact { .. } => ResourceClass::Artifacts,
                    };
                    inner.model.resource_content = Some(value);
                    mark_ready(&mut inner.model, class);
                    ApplyOutcome::Updated
                } else {
                    ApplyOutcome::Ignored
                }
            }
            StateUpdate::LocalPreferencesLoaded(value) => {
                inner.model.local_preferences = value;
                ApplyOutcome::Updated
            }
            StateUpdate::CanonicalEvent(event) => apply_event(&mut inner, *event)?,
            StateUpdate::ActionPending { id, action } => {
                let operation = action.operation_identity();
                if let Some(class) = operation.kind.resource_class() {
                    inner
                        .model
                        .resource_states
                        .insert(class, ResourceState::Loading);
                }
                inner.model.pending_actions.insert(
                    id.clone(),
                    PendingAction {
                        id,
                        operation,
                        action,
                        state: PendingState::Dispatching,
                    },
                );
                ApplyOutcome::Updated
            }
            StateUpdate::ActionAwaitingEvent(id) => {
                if let Some(pending) = inner.model.pending_actions.get_mut(&id) {
                    pending.state = PendingState::AwaitingCanonicalEvent;
                    ApplyOutcome::Updated
                } else {
                    ApplyOutcome::Ignored
                }
            }
            StateUpdate::ActionFailed { id, reason } => {
                if let Some(pending) = inner.model.pending_actions.get_mut(&id) {
                    pending.state = PendingState::Failed {
                        reason: reason.clone(),
                    };
                    if let Some(class) = pending.operation.kind.resource_class() {
                        inner
                            .model
                            .resource_states
                            .insert(class, ResourceState::Failed { reason });
                    }
                    ApplyOutcome::Updated
                } else {
                    ApplyOutcome::Ignored
                }
            }
            StateUpdate::ActionFinished(id) => {
                if inner.model.pending_actions.remove(&id).is_some() {
                    ApplyOutcome::Updated
                } else {
                    ApplyOutcome::Ignored
                }
            }
            StateUpdate::DispatchFailed { operation, reason } => {
                inner.model.latest_dispatch_failure = Some(DispatchFailure { operation, reason });
                ApplyOutcome::Updated
            }
            StateUpdate::ResourceStateChanged { class, state } => {
                inner.model.resource_states.insert(class, state);
                ApplyOutcome::Updated
            }
        };
        if matches!(
            outcome,
            ApplyOutcome::Updated | ApplyOutcome::Event(IngestOutcome::Applied)
        ) {
            bump_revision(&mut inner.model);
        }
        Ok(outcome)
    }
}

fn bump_revision(model: &mut DesktopReadModel) {
    model.revision = model.revision.saturating_add(1);
}

fn mark_ready(model: &mut DesktopReadModel, class: ResourceClass) {
    model.resource_states.insert(class, ResourceState::Ready);
}

fn apply_event(inner: &mut StoreInner, event: EventEnvelope) -> Result<ApplyOutcome, StoreError> {
    let Some(run_id) = event.run_id.clone() else {
        return Err(EventLogError::MissingRun {
            event_id: event.event_id,
        }
        .into());
    };
    let retained = event.clone();
    let outcome = inner
        .event_logs
        .entry(run_id.clone())
        .or_insert_with(|| RunEventLog::new(run_id.clone()))
        .ingest(event)?;
    match &outcome {
        IngestOutcome::Applied => {
            inner
                .model
                .transcripts
                .entry(run_id.clone())
                .or_default()
                .push(TranscriptEntry::from_event(retained.clone()));
            project_payload(&mut inner.model, &retained);
            for class in ResourceClass::impacted_by_event(retained.event_kind.as_str()) {
                inner.model.resource_states.insert(
                    class,
                    ResourceState::Stale {
                        reason: format!(
                            "{} at sequence {} is awaiting query reconciliation",
                            retained.event_kind, retained.sequence
                        ),
                    },
                );
            }
            mark_ready(&mut inner.model, ResourceClass::CanonicalEvents);
            inner.model.connection = ConnectionState::Connected {
                run_id: Some(run_id),
                sequence: retained.sequence,
            };
        }
        IngestOutcome::Gap(gap) => {
            inner.model.connection = ConnectionState::Stale {
                run_id,
                sequence: gap.expected_sequence.saturating_sub(1),
                reason: format!(
                    "event sequence gap: expected {}, received {}",
                    gap.expected_sequence, gap.received_sequence
                ),
            };
            bump_revision(&mut inner.model);
        }
        IngestOutcome::Duplicate | IngestOutcome::Stale => {}
    }
    Ok(ApplyOutcome::Event(outcome))
}

fn payload<T: serde::de::DeserializeOwned>(event: &EventEnvelope) -> Option<T> {
    serde_json::from_value(Value::Object(
        event
            .payload
            .clone()
            .into_iter()
            .collect::<serde_json::Map<String, Value>>(),
    ))
    .ok()
}

/// Projects only complete canonical payloads. If an event payload is intentionally terse, the
/// raw transcript remains authoritative and the effect coordinator refreshes the query model.
fn project_payload(model: &mut DesktopReadModel, event: &EventEnvelope) {
    let kind = event.event_kind.as_str();
    if kind == "task.removed" {
        if let Some(task_id) = event.task_id.as_ref() {
            model.tasks.remove(task_id);
        }
        return;
    }
    if kind.starts_with("task.") {
        if let Some(value) = payload::<Task>(event) {
            model.tasks.insert(value.id.clone(), value);
        }
    } else if kind.starts_with("agent.instance_") {
        if let Some(value) = payload::<AgentInstance>(event) {
            model.agents.insert(value.id.clone(), value);
        }
    } else if kind.starts_with("team.") {
        if let Some(value) = payload::<TeamInstance>(event) {
            model.teams.insert(value.id.clone(), value);
        }
    } else if kind.starts_with("approval.") {
        if let Some(value) = payload::<Approval>(event) {
            model.approvals.insert(value.id.clone(), value);
        }
    } else if kind.starts_with("artifact.") {
        if let Some(value) = payload::<Artifact>(event) {
            model.artifacts.insert(value.id.clone(), value);
        }
    } else if kind.starts_with("run.")
        && let Some(value) = payload::<Run>(event)
    {
        model.runs.insert(value.id.clone(), value);
    }
}
