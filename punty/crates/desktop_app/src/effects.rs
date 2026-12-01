use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fmt::{Debug, Formatter};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use async_trait::async_trait;
use desktop_api::{
    ApiError, ApprovalFilter, ArtifactId, AuthConfig, BearerCredential, Capabilities,
    CredentialProvider, EventStreamMessage, PuntyApi, ReqwestPuntyApi, Run, RunId, UpdateRunModel,
    UpdateTool, UpdateWorkspace, WorkspaceGitDiffQuery, WorkspaceId, WorkspaceState,
};
use desktop_state::{
    ActionDispatcher, ActionId, ApplyOutcome, ConnectionState, DesktopAction, DesktopStore,
    DispatchError, IngestOutcome, ReconnectPolicy, ResourceClass, ResourceContent, ResourceState,
    SnapshotPager, StateUpdate, StoreError, SyncError, TransferKind, TransferRecord,
};
use futures::StreamExt;
use thiserror::Error;
use tokio::runtime::Handle;
use tokio::task::AbortHandle;

use crate::{
    DesktopFileTransfers, DesktopPersistence, DesktopSession, FileTransferError,
    FilesystemFileTransfers, PersistenceError, SelectionState, UiInvalidationHub,
};

const CANONICAL_CONFIRMATION_TIMEOUT: Duration = Duration::from_secs(30);
const CANONICAL_CONFIRMATION_POLL_INTERVAL: Duration = Duration::from_millis(50);

/// Reads the operator credential from one named environment variable on demand.
/// Only the variable name is retained; neither Debug nor persistence can expose its value.
#[derive(Clone)]
pub struct EnvironmentCredentialProvider {
    variable: Arc<str>,
}

impl EnvironmentCredentialProvider {
    pub fn new(variable: impl Into<String>) -> Result<Self, ApiError> {
        let variable = variable.into();
        let mut characters = variable.chars();
        let valid = characters
            .next()
            .is_some_and(|value| value == '_' || value.is_ascii_alphabetic())
            && characters.all(|value| value == '_' || value.is_ascii_alphanumeric());
        if !valid {
            return Err(ApiError::Credential(
                "credential environment variable name is invalid".to_owned(),
            ));
        }
        Ok(Self {
            variable: Arc::from(variable),
        })
    }

    pub fn variable(&self) -> &str {
        &self.variable
    }
}

impl Debug for EnvironmentCredentialProvider {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("EnvironmentCredentialProvider")
            .field("variable", &self.variable)
            .field("credential", &"[REDACTED]")
            .finish()
    }
}

#[async_trait]
impl CredentialProvider for EnvironmentCredentialProvider {
    async fn bearer(&self) -> Result<Option<BearerCredential>, ApiError> {
        match env::var(self.variable()) {
            Ok(value) => BearerCredential::new(value).map(Some),
            Err(env::VarError::NotPresent) => Ok(None),
            Err(env::VarError::NotUnicode(_)) => Err(ApiError::Credential(format!(
                "{} is not valid Unicode",
                self.variable()
            ))),
        }
    }
}

pub fn http_api(
    endpoint: &str,
    token_environment_variable: &str,
) -> Result<Arc<dyn PuntyApi>, ApiError> {
    let credentials: Arc<dyn CredentialProvider> = Arc::new(EnvironmentCredentialProvider::new(
        token_environment_variable,
    )?);
    let client = reqwest::Client::builder()
        .connect_timeout(Duration::from_secs(5))
        // A client-wide deadline would also terminate the long-lived SSE response while healthy
        // heartbeats are arriving. Connection establishment remains bounded; transport failures
        // reconnect from the canonical sequence cursor.
        .user_agent(concat!("punty-desktop/", env!("CARGO_PKG_VERSION")))
        .build()
        .map_err(|error| ApiError::Transport(error.to_string()))?;
    Ok(Arc::new(ReqwestPuntyApi::new(
        endpoint,
        client,
        credentials,
    )?))
}

#[derive(Clone, Debug)]
pub struct BootstrapSelection {
    pub workspace_id: Option<String>,
    pub run_id: Option<String>,
    pub active_agent_by_run: BTreeMap<String, String>,
    pub config_page_id: Option<String>,
    pub open_file: Option<(String, String)>,
    pub open_artifact_id: Option<String>,
}

impl From<&SelectionState> for BootstrapSelection {
    fn from(value: &SelectionState) -> Self {
        Self {
            workspace_id: value.workspace_id.clone(),
            run_id: value.run_id.clone(),
            active_agent_by_run: value.active_agent_by_run.clone(),
            config_page_id: value.config_page_id.clone(),
            open_file: value
                .open_file
                .as_ref()
                .map(|value| (value.workspace_id.clone(), value.path.clone())),
            open_artifact_id: value.open_artifact_id.clone(),
        }
    }
}

#[derive(Clone, Debug)]
pub struct BootstrapReport {
    pub auth: AuthConfig,
    pub selected_workspace_id: Option<WorkspaceId>,
    pub selected_run_id: Option<RunId>,
    pub snapshot_events: usize,
}

/// Loads the authoritative query models and canonical history needed for the first useful frame.
pub async fn bootstrap_store(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    selection: &BootstrapSelection,
) -> Result<BootstrapReport, EffectError> {
    store.apply(StateUpdate::Connection(ConnectionState::Connecting))?;

    mark_resources_loading(
        store,
        &[
            ResourceClass::Health,
            ResourceClass::Capabilities,
            ResourceClass::EventContract,
            ResourceClass::Workspaces,
        ],
    )?;

    let auth = api.auth_config().await?;
    let (health, capabilities, event_contract, workspaces) = tokio::join!(
        api.health(),
        api.capabilities(),
        api.event_contract(),
        api.list_workspaces(),
    );
    if let Err(error) = &health {
        mark_resource_failed(store, ResourceClass::Health, error.to_string())?;
    }
    if let Err(error) = &capabilities {
        mark_resource_failed(store, ResourceClass::Capabilities, error.to_string())?;
    }
    if let Err(error) = &workspaces {
        mark_resource_failed(store, ResourceClass::Workspaces, error.to_string())?;
    }
    let health = health?;
    let capabilities = capabilities?;
    let workspaces = workspaces?;
    let canonical_events = capability_supported(&capabilities, "canonical_events");
    let event_contract = match event_contract {
        Ok(value) => Some(value),
        Err(error) if canonical_events => {
            mark_resource_failed(store, ResourceClass::EventContract, error.to_string())?;
            return Err(error.into());
        }
        Err(_) => {
            mark_resource_unavailable(
                store,
                ResourceClass::EventContract,
                "backend capability canonical_events is disabled",
            )?;
            None
        }
    };
    if let Some(event_contract) = event_contract.as_ref()
        && canonical_events
    {
        if event_contract.api_version != "v1"
            || event_contract.envelope_version != 1
            || event_contract.cursor.field != "sequence"
            || event_contract.cursor.scope != "run"
            || event_contract.cursor.initial_value != 0
            || event_contract.cursor.snapshot_page_size != 1_000
            || event_contract.cursor.sse_query_parameter != "after_sequence"
            || event_contract.cursor.last_event_id_is_cursor
        {
            mark_resource_failed(
                store,
                ResourceClass::EventContract,
                "backend event stream contract is not supported by this desktop build",
            )?;
            return Err(EffectError::Protocol(
                "backend event stream contract is not supported by this desktop build".to_owned(),
            ));
        }
        if health.event_vocabulary_size as usize != event_contract.event_kinds.len()
            && !event_contract.event_kinds.is_empty()
        {
            mark_resource_failed(
                store,
                ResourceClass::EventContract,
                "backend event vocabulary size does not match its discovery contract",
            )?;
            return Err(EffectError::Protocol(
                "backend event vocabulary size does not match its discovery contract".to_owned(),
            ));
        }
    }
    store.apply(StateUpdate::HealthLoaded(health))?;
    store.apply(StateUpdate::CapabilitiesLoaded(capabilities.clone()))?;
    if let Some(event_contract) = event_contract {
        store.apply(StateUpdate::EventContractLoaded(event_contract))?;
    }
    store.apply(StateUpdate::WorkspacesLoaded(workspaces.clone()))?;

    let dynamic_agents = capability_supported(&capabilities, "dynamic_agents");
    let agent_definitions = async {
        if dynamic_agents {
            Some(api.list_agent_definitions().await)
        } else {
            None
        }
    };
    mark_resources_loading(
        store,
        &[
            ResourceClass::Models,
            ResourceClass::ModelProviders,
            ResourceClass::ModelHealth,
            ResourceClass::ModelLeases,
            ResourceClass::Tools,
        ],
    )?;
    if dynamic_agents {
        mark_resources_loading(store, &[ResourceClass::AgentDefinitions])?;
    } else {
        mark_resource_unavailable(
            store,
            ResourceClass::AgentDefinitions,
            "backend capability dynamic_agents is disabled",
        )?;
    }
    let (agent_definitions, models, model_providers, model_health, model_leases, tools) = tokio::join!(
        agent_definitions,
        api.list_models(),
        api.list_model_providers(),
        api.model_health(),
        api.model_leases(),
        api.list_tools(),
    );
    if let Some(values) = agent_definitions {
        apply_query_result(
            store,
            ResourceClass::AgentDefinitions,
            values,
            StateUpdate::AgentDefinitionsLoaded,
        )?;
    }
    apply_query_result(
        store,
        ResourceClass::Models,
        models,
        StateUpdate::ModelsLoaded,
    )?;
    apply_query_result(
        store,
        ResourceClass::ModelProviders,
        model_providers,
        StateUpdate::ModelProvidersLoaded,
    )?;
    apply_query_result(
        store,
        ResourceClass::ModelHealth,
        model_health,
        StateUpdate::ModelHealthLoaded,
    )?;
    apply_query_result(
        store,
        ResourceClass::ModelLeases,
        model_leases,
        StateUpdate::ModelLeasesLoaded,
    )?;
    apply_query_result(store, ResourceClass::Tools, tools, StateUpdate::ToolsLoaded)?;

    let selected_workspace_id = selection
        .workspace_id
        .as_deref()
        .map(WorkspaceId::new)
        .filter(|candidate| workspaces.iter().any(|value| &value.id == candidate))
        .or_else(|| workspaces.first().map(|value| value.id.clone()));

    let mut selected_run_id = None;
    let mut snapshot_events = 0;
    if let Some(workspace_id) = selected_workspace_id.clone() {
        store.apply_local_action(&DesktopAction::SelectWorkspace {
            workspace_id: workspace_id.clone(),
        })?;
        refresh_workspace(api, store, &workspace_id, Some(&workspace_id)).await?;
        let model = store.snapshot()?;
        let mut workspace_runs: Vec<_> = model
            .runs
            .values()
            .filter(|run| run.workspace_id == workspace_id)
            .collect();
        workspace_runs.sort_by(|left, right| right.updated_at.cmp(&left.updated_at));
        selected_run_id = selection
            .run_id
            .as_deref()
            .map(RunId::new)
            .filter(|candidate| workspace_runs.iter().any(|value| &value.id == candidate))
            .or_else(|| workspace_runs.first().map(|value| value.id.clone()));

        if let Some(run_id) = selected_run_id.clone() {
            store.apply_local_action(&DesktopAction::SelectRun {
                run_id: run_id.clone(),
            })?;
            refresh_run(api, store, &run_id, Some(&run_id)).await?;
            if let Some(agent_id) = selection.active_agent_by_run.get(run_id.as_str()) {
                let agent_id = desktop_api::AgentInstanceId::new(agent_id);
                if store.snapshot()?.agents.contains_key(&agent_id) {
                    store.apply_local_action(&DesktopAction::SelectAgent {
                        run_id: run_id.clone(),
                        agent_instance_id: agent_id,
                    })?;
                }
            }
            snapshot_events = synchronize_snapshot(api, store, &run_id).await?;
        }
    }

    if let Some(page_id) = selection.config_page_id.as_deref() {
        store.apply_local_action(&DesktopAction::SwitchConfigPage {
            page_id: desktop_state::ConfigPageId::new(page_id),
        })?;
    }
    let model = store.snapshot()?;
    if let Some((workspace_id, path)) = selection.open_file.as_ref() {
        let workspace_id = WorkspaceId::new(workspace_id);
        if model
            .workspace_files
            .get(&workspace_id)
            .is_some_and(|files| files.iter().any(|file| &file.path == path))
        {
            store.apply_local_action(&DesktopAction::OpenFile {
                workspace_id,
                path: path.clone(),
            })?;
        }
    } else if let Some(artifact_id) = selection.open_artifact_id.as_deref() {
        let artifact_id = ArtifactId::new(artifact_id);
        if model.artifacts.contains_key(&artifact_id) {
            store.apply_local_action(&DesktopAction::OpenArtifact { artifact_id })?;
        }
    }
    let sequence = selected_run_id
        .as_ref()
        .map(|run_id| store.event_cursor(run_id))
        .transpose()?
        .unwrap_or_default();
    store.apply(StateUpdate::Connection(ConnectionState::Connected {
        run_id: selected_run_id.clone(),
        sequence,
    }))?;
    Ok(BootstrapReport {
        auth,
        selected_workspace_id,
        selected_run_id,
        snapshot_events,
    })
}

async fn refresh_workspace(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    workspace_id: &WorkspaceId,
    required_selection: Option<&WorkspaceId>,
) -> Result<bool, EffectError> {
    let capabilities = store.snapshot()?.capabilities;
    let schedules_supported = capabilities
        .as_ref()
        .is_none_or(|value| capability_supported(value, "durable_scheduler"));
    let knowledge_supported = capabilities
        .as_ref()
        .is_none_or(|value| capability_supported(value, "named_knowledge_bases"));
    mark_resources_loading(
        store,
        &[
            ResourceClass::Runs,
            ResourceClass::Files,
            ResourceClass::WorkspaceGit,
        ],
    )?;
    if schedules_supported {
        mark_resources_loading(store, &[ResourceClass::Schedules])?;
    } else {
        mark_resource_unavailable(
            store,
            ResourceClass::Schedules,
            "backend capability durable_scheduler is disabled",
        )?;
    }
    if knowledge_supported {
        mark_resources_loading(store, &[ResourceClass::KnowledgeBases])?;
    } else {
        mark_resource_unavailable(
            store,
            ResourceClass::KnowledgeBases,
            "backend capability named_knowledge_bases is disabled",
        )?;
    }
    let default_git_diff = WorkspaceGitDiffQuery::default();
    let schedules = async {
        if schedules_supported {
            Some(api.list_schedules(workspace_id, false).await)
        } else {
            None
        }
    };
    let knowledge_bases = async {
        if knowledge_supported {
            Some(api.list_knowledge_bases(workspace_id).await)
        } else {
            None
        }
    };
    let (runs, files, schedules, knowledge_bases, git_status, git_diff) = tokio::join!(
        api.list_runs(workspace_id),
        api.list_files(workspace_id, ""),
        schedules,
        knowledge_bases,
        api.workspace_git_status(workspace_id),
        api.workspace_git_diff(workspace_id, &default_git_diff),
    );
    if required_selection.is_some_and(|expected| {
        store.snapshot().map_or(true, |model| {
            model.selected_workspace_id.as_ref() != Some(expected)
        })
    }) {
        return Ok(false);
    }
    apply_query_result(store, ResourceClass::Runs, runs, |values| {
        StateUpdate::RunsLoaded {
            workspace_id: workspace_id.clone(),
            values,
        }
    })?;
    apply_query_result(store, ResourceClass::Files, files, |values| {
        StateUpdate::FilesLoaded {
            workspace_id: workspace_id.clone(),
            values,
        }
    })?;
    if let Some(values) = schedules {
        apply_query_result(store, ResourceClass::Schedules, values, |values| {
            StateUpdate::SchedulesLoaded {
                workspace_id: workspace_id.clone(),
                values,
            }
        })?;
    }
    if let Some(values) = knowledge_bases {
        apply_query_result(store, ResourceClass::KnowledgeBases, values, |values| {
            StateUpdate::KnowledgeBasesLoaded {
                workspace_id: workspace_id.clone(),
                values,
            }
        })?;
    }
    apply_git_results(store, git_status, git_diff)?;
    Ok(true)
}

async fn refresh_run(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run_id: &RunId,
    required_selection: Option<&RunId>,
) -> Result<bool, EffectError> {
    let known_run = store.snapshot()?.runs.get(run_id).cloned();
    let run = match api.get_run(run_id).await {
        Ok(value) => value,
        Err(error) => {
            mark_resource_failed(store, ResourceClass::Runs, error.to_string())?;
            match known_run {
                Some(value) => value,
                None => return Err(error.into()),
            }
        }
    };
    refresh_run_projections(api, store, &run, required_selection).await
}

async fn refresh_run_projections(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run: &Run,
    required_selection: Option<&RunId>,
) -> Result<bool, EffectError> {
    let run_id = &run.id;
    let workspace_id = &run.workspace_id;
    let capabilities = store.snapshot()?.capabilities;
    let agents_supported = capabilities
        .as_ref()
        .is_none_or(|value| capability_supported(value, "dynamic_agents"));
    let approvals_supported = capabilities
        .as_ref()
        .is_none_or(|value| capability_supported(value, "resumable_tool_approvals"));
    mark_resources_loading(
        store,
        &[
            ResourceClass::Runs,
            ResourceClass::Tasks,
            ResourceClass::Contexts,
            ResourceClass::Executions,
            ResourceClass::Artifacts,
        ],
    )?;
    if agents_supported {
        mark_resources_loading(store, &[ResourceClass::Agents, ResourceClass::Teams])?;
    } else {
        mark_resource_unavailable(
            store,
            ResourceClass::Agents,
            "backend capability dynamic_agents is disabled",
        )?;
        mark_resource_unavailable(
            store,
            ResourceClass::Teams,
            "backend capability dynamic_agents is disabled",
        )?;
    }
    if approvals_supported {
        mark_resources_loading(store, &[ResourceClass::Approvals])?;
    } else {
        mark_resource_unavailable(
            store,
            ResourceClass::Approvals,
            "backend capability resumable_tool_approvals is disabled",
        )?;
    }
    let approval_filter = ApprovalFilter {
        state: None,
        run_id: Some(run_id.clone()),
    };
    let agents = async {
        if agents_supported {
            Some(api.list_agents(run_id).await)
        } else {
            None
        }
    };
    let teams = async {
        if agents_supported {
            Some(api.list_teams(run_id).await)
        } else {
            None
        }
    };
    let approvals = async {
        if approvals_supported {
            Some(api.list_approvals(&approval_filter).await)
        } else {
            None
        }
    };
    let (runs, tasks, agents, teams, contexts, executions, approvals, artifacts) = tokio::join!(
        api.list_runs(workspace_id),
        api.list_tasks(run_id),
        agents,
        teams,
        api.list_contexts(run_id),
        api.list_executions(run_id),
        approvals,
        api.list_artifacts(workspace_id, Some(run_id)),
    );
    if required_selection.is_some_and(|expected| {
        store.snapshot().map_or(true, |model| {
            model.selected_run_id.as_ref() != Some(expected)
        })
    }) {
        return Ok(false);
    }
    apply_query_result(store, ResourceClass::Runs, runs, |values| {
        StateUpdate::RunsLoaded {
            workspace_id: workspace_id.clone(),
            values,
        }
    })?;
    apply_query_result(store, ResourceClass::Tasks, tasks, |values| {
        StateUpdate::TasksLoaded {
            run_id: run_id.clone(),
            values,
        }
    })?;
    if let Some(values) = agents {
        apply_query_result(store, ResourceClass::Agents, values, |values| {
            StateUpdate::AgentsLoaded {
                run_id: run_id.clone(),
                values,
            }
        })?;
    }
    if let Some(values) = teams {
        apply_query_result(store, ResourceClass::Teams, values, |values| {
            StateUpdate::TeamsLoaded {
                run_id: run_id.clone(),
                values,
            }
        })?;
    }
    apply_query_result(store, ResourceClass::Contexts, contexts, |values| {
        StateUpdate::ContextsLoaded {
            run_id: run_id.clone(),
            values,
        }
    })?;
    apply_query_result(store, ResourceClass::Executions, executions, |values| {
        StateUpdate::ExecutionsLoaded {
            run_id: run_id.clone(),
            values,
        }
    })?;
    if let Some(values) = approvals {
        apply_query_result(
            store,
            ResourceClass::Approvals,
            values,
            StateUpdate::ApprovalsLoaded,
        )?;
    }
    apply_query_result(
        store,
        ResourceClass::Artifacts,
        artifacts,
        StateUpdate::ArtifactsLoaded,
    )?;
    Ok(true)
}

async fn synchronize_snapshot(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run_id: &RunId,
) -> Result<usize, EffectError> {
    if store
        .snapshot()?
        .capabilities
        .as_ref()
        .is_some_and(|value| !capability_supported(value, "canonical_events"))
    {
        mark_resource_unavailable(
            store,
            ResourceClass::CanonicalEvents,
            "backend capability canonical_events is disabled",
        )?;
        return Ok(0);
    }
    mark_resources_loading(store, &[ResourceClass::CanonicalEvents])?;
    let after_sequence = store.event_cursor(run_id)?;
    let batch = match SnapshotPager::default()
        .load_missing(api, run_id, after_sequence)
        .await
    {
        Ok(value) => value,
        Err(error) => {
            mark_resource_failed(store, ResourceClass::CanonicalEvents, error.to_string())?;
            return Ok(0);
        }
    };
    if store.snapshot()?.selected_run_id.as_ref() != Some(run_id) {
        return Ok(0);
    }
    let event_count = batch.events.len();
    let mut stale = BTreeSet::new();
    let mut stale_artifact_states = BTreeSet::new();
    for event in batch.events {
        let impacted = ResourceClass::impacted_by_event(event.event_kind.as_str());
        if impacted.contains(&ResourceClass::ArtifactStates) {
            stale_artifact_states.insert(ArtifactId::new(event.aggregate.id.clone()));
        }
        stale.extend(impacted);
        store.apply(StateUpdate::CanonicalEvent(Box::new(event)))?;
    }
    reconcile_resource_classes(api, store, run_id, &stale).await?;
    reconcile_artifact_states(api, store, run_id, &stale_artifact_states).await?;
    store.apply(StateUpdate::ResourceStateChanged {
        class: ResourceClass::CanonicalEvents,
        state: ResourceState::Ready,
    })?;
    Ok(event_count)
}

fn capability_supported(capabilities: &Capabilities, name: &str) -> bool {
    capabilities.enabled(name) != Some(false)
}

fn mark_resources_loading(
    store: &DesktopStore,
    classes: &[ResourceClass],
) -> Result<(), StoreError> {
    for class in classes {
        store.apply(StateUpdate::ResourceStateChanged {
            class: *class,
            state: ResourceState::Loading,
        })?;
    }
    Ok(())
}

fn mark_resource_unavailable(
    store: &DesktopStore,
    class: ResourceClass,
    reason: impl Into<String>,
) -> Result<(), StoreError> {
    store.apply(StateUpdate::ResourceStateChanged {
        class,
        state: ResourceState::Unavailable {
            reason: reason.into(),
        },
    })?;
    Ok(())
}

fn mark_resource_failed(
    store: &DesktopStore,
    class: ResourceClass,
    reason: impl Into<String>,
) -> Result<(), StoreError> {
    store.apply(StateUpdate::ResourceStateChanged {
        class,
        state: ResourceState::Failed {
            reason: reason.into(),
        },
    })?;
    Ok(())
}

fn mark_resource_stale(
    store: &DesktopStore,
    class: ResourceClass,
    reason: impl Into<String>,
) -> Result<(), StoreError> {
    store.apply(StateUpdate::ResourceStateChanged {
        class,
        state: ResourceState::Stale {
            reason: reason.into(),
        },
    })?;
    Ok(())
}

fn apply_query_result<T>(
    store: &DesktopStore,
    class: ResourceClass,
    result: Result<T, ApiError>,
    update: impl FnOnce(T) -> StateUpdate,
) -> Result<(), StoreError> {
    match result {
        Ok(value) => {
            store.apply(update(value))?;
        }
        Err(error) => mark_resource_failed(store, class, error.to_string())?,
    }
    Ok(())
}

fn apply_reconciliation_result<T>(
    store: &DesktopStore,
    run_id: &RunId,
    class: ResourceClass,
    result: Result<T, ApiError>,
    update: impl FnOnce(T) -> StateUpdate,
) -> Result<bool, StoreError> {
    if store.snapshot()?.selected_run_id.as_ref() != Some(run_id) {
        return Ok(false);
    }
    match result {
        Ok(value) => {
            store.apply(update(value))?;
        }
        Err(error) => {
            mark_resource_stale(store, class, format!("canonical refresh failed: {error}"))?
        }
    }
    Ok(true)
}

fn apply_git_results(
    store: &DesktopStore,
    status: Result<desktop_api::WorkspaceGitStatus, ApiError>,
    diff: Result<desktop_api::WorkspaceGitDiff, ApiError>,
) -> Result<(), StoreError> {
    let mut failures = Vec::new();
    match status {
        Ok(value) => {
            store.apply(StateUpdate::WorkspaceGitStatusLoaded(value))?;
        }
        Err(error) => failures.push(format!("status: {error}")),
    }
    match diff {
        Ok(value) => {
            store.apply(StateUpdate::WorkspaceGitDiffLoaded(value))?;
        }
        Err(error) => failures.push(format!("diff: {error}")),
    }
    if !failures.is_empty() {
        mark_resource_failed(store, ResourceClass::WorkspaceGit, failures.join("; "))?;
    }
    Ok(())
}

/// Refreshes only query classes invalidated by an accepted canonical event. API failures retain
/// the previous projection and leave that class explicitly stale; they never tear down SSE.
async fn reconcile_resource_classes(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run_id: &RunId,
    classes: &BTreeSet<ResourceClass>,
) -> Result<(), EffectError> {
    let model = store.snapshot()?;
    if model.selected_run_id.as_ref() != Some(run_id) {
        return Ok(());
    }
    let Some(run) = model.runs.get(run_id).cloned() else {
        return Ok(());
    };
    let capabilities = model.capabilities;
    let workspace_id = run.workspace_id;

    for class in classes {
        match class {
            ResourceClass::Health => {
                let result = api.health().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::HealthLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::Capabilities => {
                let result = api.capabilities().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::CapabilitiesLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::Workspaces => {
                let result = api.list_workspaces().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::WorkspacesLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::Runs => {
                let result = api.list_runs(&workspace_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::RunsLoaded {
                        workspace_id: workspace_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::Tasks => {
                let result = api.list_tasks(run_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::TasksLoaded {
                        run_id: run_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::Agents => {
                if capabilities
                    .as_ref()
                    .is_some_and(|value| !capability_supported(value, "dynamic_agents"))
                {
                    mark_resource_unavailable(
                        store,
                        *class,
                        "backend capability dynamic_agents is disabled",
                    )?;
                    continue;
                }
                let result = api.list_agents(run_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::AgentsLoaded {
                        run_id: run_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::Teams => {
                if capabilities
                    .as_ref()
                    .is_some_and(|value| !capability_supported(value, "dynamic_agents"))
                {
                    mark_resource_unavailable(
                        store,
                        *class,
                        "backend capability dynamic_agents is disabled",
                    )?;
                    continue;
                }
                let result = api.list_teams(run_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::TeamsLoaded {
                        run_id: run_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::AgentDefinitions => {
                let result = api.list_agent_definitions().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::AgentDefinitionsLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::Approvals => {
                let filter = ApprovalFilter {
                    state: None,
                    run_id: Some(run_id.clone()),
                };
                let result = api.list_approvals(&filter).await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::ApprovalsLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::Artifacts => {
                let result = api.list_artifacts(&workspace_id, Some(run_id)).await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::ArtifactsLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::Contexts => {
                let result = api.list_contexts(run_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::ContextsLoaded {
                        run_id: run_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::Executions => {
                let result = api.list_executions(run_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::ExecutionsLoaded {
                        run_id: run_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::Files => {
                let result = api.list_files(&workspace_id, "").await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::FilesLoaded {
                        workspace_id: workspace_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::WorkspaceGit => {
                let query = store
                    .snapshot()?
                    .workspace_git_diff_query_by_workspace
                    .get(&workspace_id)
                    .cloned()
                    .unwrap_or_default();
                let (status, diff) = tokio::join!(
                    api.workspace_git_status(&workspace_id),
                    api.workspace_git_diff(&workspace_id, &query),
                );
                if store.snapshot()?.selected_run_id.as_ref() != Some(run_id) {
                    return Ok(());
                }
                let mut failures = Vec::new();
                match status {
                    Ok(value) => {
                        store.apply(StateUpdate::WorkspaceGitStatusLoaded(value))?;
                    }
                    Err(error) => failures.push(format!("status: {error}")),
                }
                match diff {
                    Ok(value) => {
                        store.apply(StateUpdate::WorkspaceGitDiffLoaded(value))?;
                    }
                    Err(error) => failures.push(format!("diff: {error}")),
                }
                if !failures.is_empty() {
                    mark_resource_stale(store, *class, failures.join("; "))?;
                }
            }
            ResourceClass::KnowledgeBases => {
                if capabilities
                    .as_ref()
                    .is_some_and(|value| !capability_supported(value, "named_knowledge_bases"))
                {
                    mark_resource_unavailable(
                        store,
                        *class,
                        "backend capability named_knowledge_bases is disabled",
                    )?;
                    continue;
                }
                let result = api.list_knowledge_bases(&workspace_id).await;
                if !apply_reconciliation_result(store, run_id, *class, result, |values| {
                    StateUpdate::KnowledgeBasesLoaded {
                        workspace_id: workspace_id.clone(),
                        values,
                    }
                })? {
                    return Ok(());
                }
            }
            ResourceClass::Models => {
                let result = api.list_models().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::ModelsLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::ModelHealth => {
                let result = api.model_health().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::ModelHealthLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::ModelLeases => {
                let result = api.model_leases().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::ModelLeasesLoaded,
                )? {
                    return Ok(());
                }
            }
            ResourceClass::ModelProviders => {
                let result = api.list_model_providers().await;
                if !apply_reconciliation_result(
                    store,
                    run_id,
                    *class,
                    result,
                    StateUpdate::ModelProvidersLoaded,
                )? {
                    return Ok(());
                }
            }
            // These classes either have no collection endpoint in `PuntyApi`, require an
            // aggregate identifier not present in every event, or are never invalidated by SSE.
            // Their stale state is intentional and renderable instead of being silently cleared.
            ResourceClass::ArtifactStates
            | ResourceClass::Memory
            | ResourceClass::EventContract
            | ResourceClass::Schedules
            | ResourceClass::Tools
            | ResourceClass::CanonicalEvents
            | ResourceClass::ModelDiscovery
            | ResourceClass::EventChain
            | ResourceClass::Transfers => {}
        }
    }
    Ok(())
}

async fn reconcile_artifact_states(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run_id: &RunId,
    artifact_ids: &BTreeSet<ArtifactId>,
) -> Result<(), EffectError> {
    for artifact_id in artifact_ids {
        let result = api.artifact_state(artifact_id).await;
        if !apply_reconciliation_result(
            store,
            run_id,
            ResourceClass::ArtifactStates,
            result,
            StateUpdate::ArtifactStateLoaded,
        )? {
            return Ok(());
        }
    }
    Ok(())
}

pub struct RunStreamManager {
    runtime: Handle,
    api: Arc<dyn PuntyApi>,
    store: Arc<DesktopStore>,
    invalidation: UiInvalidationHub,
    reconnect: ReconnectPolicy,
    active: Mutex<Option<(RunId, AbortHandle)>>,
}

impl Debug for RunStreamManager {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("RunStreamManager")
            .field("active_run", &self.active_run())
            .field("reconnect", &self.reconnect)
            .finish_non_exhaustive()
    }
}

impl RunStreamManager {
    pub fn new(runtime: Handle, api: Arc<dyn PuntyApi>, store: Arc<DesktopStore>) -> Self {
        Self::with_invalidation(runtime, api, store, UiInvalidationHub::default())
    }

    pub fn with_invalidation(
        runtime: Handle,
        api: Arc<dyn PuntyApi>,
        store: Arc<DesktopStore>,
        invalidation: UiInvalidationHub,
    ) -> Self {
        Self {
            runtime,
            api,
            store,
            invalidation,
            reconnect: ReconnectPolicy::default(),
            active: Mutex::new(None),
        }
    }

    pub fn start(&self, run_id: RunId) {
        self.stop();
        if self.store.snapshot().ok().is_some_and(|model| {
            model
                .capabilities
                .as_ref()
                .is_some_and(|value| !capability_supported(value, "sse"))
        }) {
            let _ = mark_resource_unavailable(
                &self.store,
                ResourceClass::CanonicalEvents,
                "backend capability sse is disabled",
            );
            self.invalidation.invalidate();
            return;
        }
        let api = Arc::clone(&self.api);
        let store = Arc::clone(&self.store);
        let invalidation = self.invalidation.clone();
        let reconnect = self.reconnect.clone();
        let task_run_id = run_id.clone();
        let task = self.runtime.spawn(async move {
            supervise_run_stream(api, store, task_run_id, reconnect, invalidation).await;
        });
        if let Ok(mut active) = self.active.lock() {
            *active = Some((run_id, task.abort_handle()));
        } else {
            task.abort();
        }
    }

    pub fn stop(&self) {
        if let Ok(mut active) = self.active.lock()
            && let Some((_, task)) = active.take()
        {
            task.abort();
        }
    }

    pub fn active_run(&self) -> Option<RunId> {
        self.active
            .lock()
            .ok()
            .and_then(|active| active.as_ref().map(|(run_id, _)| run_id.clone()))
    }
}

impl Drop for RunStreamManager {
    fn drop(&mut self) {
        self.stop();
    }
}

async fn supervise_run_stream(
    api: Arc<dyn PuntyApi>,
    store: Arc<DesktopStore>,
    run_id: RunId,
    reconnect: ReconnectPolicy,
    invalidation: UiInvalidationHub,
) {
    let mut attempt = 0;
    loop {
        let model = match store.snapshot() {
            Ok(model) => model,
            Err(error) => {
                let _ = store.apply(StateUpdate::Connection(ConnectionState::Failed {
                    reason: error.to_string(),
                }));
                invalidation.invalidate();
                return;
            }
        };
        if model.selected_run_id.as_ref() != Some(&run_id)
            || model
                .runs
                .get(&run_id)
                .is_some_and(|run| run.state.is_terminal())
        {
            return;
        }
        let cursor = match store.event_cursor(&run_id) {
            Ok(value) => value,
            Err(error) => {
                let _ = store.apply(StateUpdate::Connection(ConnectionState::Failed {
                    reason: error.to_string(),
                }));
                invalidation.invalidate();
                return;
            }
        };
        if attempt > 0 {
            let _ = store.apply(StateUpdate::Connection(ConnectionState::Reconnecting {
                run_id: run_id.clone(),
                sequence: cursor,
                attempt,
            }));
            invalidation.invalidate();
        }
        match consume_stream(&*api, &store, &run_id, cursor, &invalidation, &mut attempt).await {
            Ok(()) => {}
            Err(EffectError::Api(error)) if error.is_authentication_failure() => {
                let _ = store.apply(StateUpdate::Connection(ConnectionState::Failed {
                    reason: error.to_string(),
                }));
                invalidation.invalidate();
                return;
            }
            Err(error) => {
                let sequence = store.event_cursor(&run_id).unwrap_or(cursor);
                let _ = store.apply(StateUpdate::Connection(ConnectionState::Stale {
                    run_id: run_id.clone(),
                    sequence,
                    reason: error.to_string(),
                }));
                invalidation.invalidate();
                if let Err(snapshot_error) = synchronize_snapshot(&*api, &store, &run_id).await {
                    let _ = store.apply(StateUpdate::Connection(ConnectionState::Stale {
                        run_id: run_id.clone(),
                        sequence,
                        reason: snapshot_error.to_string(),
                    }));
                }
                invalidation.invalidate();
            }
        }
        let Some(delay) = reconnect.delay_for(attempt) else {
            let _ = store.apply(StateUpdate::Connection(ConnectionState::Failed {
                reason: "canonical event stream exhausted its reconnect policy".to_owned(),
            }));
            invalidation.invalidate();
            return;
        };
        attempt = attempt.saturating_add(1);
        tokio::time::sleep(delay).await;
    }
}

async fn consume_stream(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run_id: &RunId,
    after_sequence: u64,
    invalidation: &UiInvalidationHub,
    reconnect_attempt: &mut u32,
) -> Result<(), EffectError> {
    let mut stream = api.event_stream(run_id, after_sequence, &[]).await?;
    // A completed HTTP/SSE handshake proves connectivity even if this particular response later
    // ends. Future transport failures should restart at the initial backoff, not inherit an old
    // outage's maximum delay.
    *reconnect_attempt = 0;
    store.apply(StateUpdate::Connection(ConnectionState::Connected {
        run_id: Some(run_id.clone()),
        sequence: after_sequence,
    }))?;
    invalidation.invalidate();
    while let Some(message) = stream.next().await {
        match message? {
            EventStreamMessage::Heartbeat { .. } => {}
            EventStreamMessage::Event(event) => {
                if event.run_id.as_ref() != Some(run_id) {
                    return Err(EffectError::Protocol(format!(
                        "event {} belongs to a different run",
                        event.event_id
                    )));
                }
                let stale: BTreeSet<_> =
                    ResourceClass::impacted_by_event(event.event_kind.as_str())
                        .into_iter()
                        .collect();
                let stale_artifact_states = if stale.contains(&ResourceClass::ArtifactStates) {
                    BTreeSet::from([ArtifactId::new(event.aggregate.id.clone())])
                } else {
                    BTreeSet::new()
                };
                let outcome = store.apply(StateUpdate::CanonicalEvent(event))?;
                invalidation.invalidate();
                if matches!(outcome, ApplyOutcome::Event(IngestOutcome::Gap(_))) {
                    return Err(EffectError::Protocol(
                        "canonical event stream contains a sequence gap".to_owned(),
                    ));
                }
                if matches!(outcome, ApplyOutcome::Event(IngestOutcome::Applied)) {
                    reconcile_resource_classes(api, store, run_id, &stale).await?;
                    reconcile_artifact_states(api, store, run_id, &stale_artifact_states).await?;
                    invalidation.invalidate();
                }
            }
        }
    }
    Err(EffectError::Protocol(
        "canonical event stream ended; reconnecting from the last sequence".to_owned(),
    ))
}

#[derive(Clone)]
pub struct EffectCoordinator {
    runtime: Handle,
    api: Arc<dyn PuntyApi>,
    store: Arc<DesktopStore>,
    invalidation: UiInvalidationHub,
    streams: Arc<RunStreamManager>,
    file_transfers: Arc<dyn DesktopFileTransfers>,
    persistence: Option<Arc<DesktopPersistence>>,
    persistence_write: Arc<Mutex<()>>,
    selection_effect: Arc<tokio::sync::Mutex<()>>,
    selected_run: Arc<Mutex<Option<RunId>>>,
    next_id: Arc<AtomicU64>,
}

impl Debug for EffectCoordinator {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("EffectCoordinator")
            .field("api", &"PuntyApi")
            .field("file_transfers", &"DesktopFileTransfers")
            .field("store", &self.store)
            .field("active_stream", &self.streams.active_run())
            .finish_non_exhaustive()
    }
}

impl EffectCoordinator {
    pub fn new(
        runtime: Handle,
        api: Arc<dyn PuntyApi>,
        store: Arc<DesktopStore>,
        persistence: Option<Arc<DesktopPersistence>>,
    ) -> Self {
        Self::with_invalidation(
            runtime,
            api,
            store,
            persistence,
            UiInvalidationHub::default(),
        )
    }

    pub fn with_invalidation(
        runtime: Handle,
        api: Arc<dyn PuntyApi>,
        store: Arc<DesktopStore>,
        persistence: Option<Arc<DesktopPersistence>>,
        invalidation: UiInvalidationHub,
    ) -> Self {
        let selected_run = store
            .snapshot()
            .ok()
            .and_then(|model| model.selected_run_id);
        let streams = Arc::new(RunStreamManager::with_invalidation(
            runtime.clone(),
            Arc::clone(&api),
            Arc::clone(&store),
            invalidation.clone(),
        ));
        Self {
            runtime,
            api,
            store,
            invalidation,
            streams,
            file_transfers: Arc::new(FilesystemFileTransfers),
            persistence,
            persistence_write: Arc::new(Mutex::new(())),
            selection_effect: Arc::new(tokio::sync::Mutex::new(())),
            selected_run: Arc::new(Mutex::new(selected_run)),
            next_id: Arc::new(AtomicU64::new(1)),
        }
    }

    /// Replaces the native source/destination adapter. Platform file-picker integration supplies
    /// explicit paths through actions; tests can install a deterministic in-memory implementation.
    pub fn with_file_transfers(mut self, value: Arc<dyn DesktopFileTransfers>) -> Self {
        self.file_transfers = value;
        self
    }

    pub fn streams(&self) -> &Arc<RunStreamManager> {
        &self.streams
    }

    pub fn invalidation(&self) -> &UiInvalidationHub {
        &self.invalidation
    }

    pub fn start_stream(&self, run_id: RunId) {
        self.streams.start(run_id);
    }

    async fn read_local_source(&self, path: String) -> Result<Vec<u8>, EffectError> {
        let transfers = Arc::clone(&self.file_transfers);
        self.runtime
            .spawn_blocking(move || transfers.read_source(&path))
            .await
            .map_err(|error| EffectError::TransferTask(error.to_string()))?
            .map_err(EffectError::from)
    }

    async fn write_local_destination(
        &self,
        path: String,
        content: Vec<u8>,
        overwrite: bool,
    ) -> Result<(), EffectError> {
        let transfers = Arc::clone(&self.file_transfers);
        self.runtime
            .spawn_blocking(move || transfers.write_destination(&path, &content, overwrite))
            .await
            .map_err(|error| EffectError::TransferTask(error.to_string()))?
            .map_err(EffectError::from)
    }

    async fn execute(&self, action: DesktopAction) -> Result<EffectCompletion, EffectError> {
        match action {
            DesktopAction::CreateWorkspace { request } => {
                let workspace = self.api.create_workspace(&request).await?;
                let mut workspaces: Vec<_> = self
                    .store
                    .snapshot()?
                    .workspaces
                    .into_values()
                    .filter(|value| value.id != workspace.id)
                    .collect();
                workspaces.push(workspace.clone());
                self.store
                    .apply(StateUpdate::WorkspacesLoaded(workspaces))?;
                self.store
                    .apply_local_action(&DesktopAction::SelectWorkspace {
                        workspace_id: workspace.id.clone(),
                    })?;
                if let Ok(mut selected_run) = self.selected_run.lock() {
                    *selected_run = None;
                }
                self.streams.stop();
                refresh_workspace(&*self.api, &self.store, &workspace.id, Some(&workspace.id))
                    .await?;
                self.store
                    .apply(StateUpdate::Connection(ConnectionState::Connected {
                        run_id: None,
                        sequence: 0,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateWorkspace {
                workspace_id,
                request,
            } => {
                let workspace = self.api.update_workspace(&workspace_id, &request).await?;
                self.store.apply(StateUpdate::WorkspaceLoaded(workspace))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::ArchiveWorkspace { workspace_id } => {
                let workspace = self
                    .api
                    .update_workspace(
                        &workspace_id,
                        &UpdateWorkspace {
                            name: None,
                            state: Some(WorkspaceState::new("archived")),
                        },
                    )
                    .await?;
                self.store.apply(StateUpdate::WorkspaceLoaded(workspace))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::SelectWorkspace { workspace_id } => {
                let _selection = self.selection_effect.lock().await;
                if self.store.snapshot()?.selected_workspace_id.as_ref() != Some(&workspace_id) {
                    return Ok(EffectCompletion::Finished);
                }
                self.streams.stop();
                let applied =
                    refresh_workspace(&*self.api, &self.store, &workspace_id, Some(&workspace_id))
                        .await?;
                if applied
                    && self.store.snapshot()?.selected_workspace_id.as_ref() == Some(&workspace_id)
                {
                    self.store
                        .apply(StateUpdate::Connection(ConnectionState::Connected {
                            run_id: None,
                            sequence: 0,
                        }))?;
                }
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CreateRun {
                workspace_id,
                request,
            } => {
                let run = self.api.create_run(&workspace_id, &request, None).await?;
                let mut runs: Vec<_> = self
                    .store
                    .snapshot()?
                    .runs
                    .into_values()
                    .filter(|value| value.workspace_id == workspace_id && value.id != run.id)
                    .collect();
                runs.push(run.clone());
                self.store.apply(StateUpdate::RunsLoaded {
                    workspace_id: workspace_id.clone(),
                    values: runs,
                })?;
                self.store.apply_local_action(&DesktopAction::SelectRun {
                    run_id: run.id.clone(),
                })?;
                if let Ok(mut selected_run) = self.selected_run.lock() {
                    *selected_run = Some(run.id.clone());
                }
                self.streams.stop();
                hydrate_created_run(&*self.api, &self.store, &run).await?;
                synchronize_snapshot(&*self.api, &self.store, &run.id).await?;
                let sequence = self.store.event_cursor(&run.id)?;
                self.store
                    .apply(StateUpdate::Connection(ConnectionState::Connected {
                        run_id: Some(run.id.clone()),
                        sequence,
                    }))?;
                self.streams.start(run.id);
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::SelectRun { run_id } => {
                let _selection = self.selection_effect.lock().await;
                if self.store.snapshot()?.selected_run_id.as_ref() != Some(&run_id) {
                    return Ok(EffectCompletion::Finished);
                }
                if !refresh_run(&*self.api, &self.store, &run_id, Some(&run_id)).await? {
                    return Ok(EffectCompletion::Finished);
                }
                synchronize_snapshot(&*self.api, &self.store, &run_id).await?;
                if self.store.snapshot()?.selected_run_id.as_ref() == Some(&run_id) {
                    let sequence = self.store.event_cursor(&run_id)?;
                    self.store
                        .apply(StateUpdate::Connection(ConnectionState::Connected {
                            run_id: Some(run_id.clone()),
                            sequence,
                        }))?;
                    self.streams.start(run_id);
                }
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::SelectAgent { .. }
            | DesktopAction::UpdateTurnPreferences { .. }
            | DesktopAction::SwitchConfigPage { .. }
            | DesktopAction::CloseResource => Ok(EffectCompletion::Finished),
            DesktopAction::SendMessage { run_id, request } => {
                // One effect call; the stable command key makes a transport retry safe.
                let after_sequence = self.store.event_cursor(&run_id)?;
                self.api.send_message(&run_id, &request).await?;
                Ok(EffectCompletion::AwaitingCanonicalEvent {
                    run_id,
                    after_sequence,
                })
            }
            DesktopAction::DecideApproval {
                approval_id,
                request,
            } => {
                let approval = self.api.decide_approval(&approval_id, &request).await?;
                let approvals = self
                    .api
                    .list_approvals(&ApprovalFilter {
                        state: None,
                        run_id: Some(approval.run_id),
                    })
                    .await?;
                self.store.apply(StateUpdate::ApprovalsLoaded(approvals))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CancelRun { run_id } => {
                let run = self.api.cancel_run(&run_id).await?;
                let runs = self.api.list_runs(&run.workspace_id).await?;
                self.store.apply(StateUpdate::RunsLoaded {
                    workspace_id: run.workspace_id,
                    values: runs,
                })?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CreateTask { run_id, request } => {
                self.api.create_task(&run_id, &request).await?;
                refresh_tasks(&*self.api, &self.store, &run_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateTask { task_id, request } => {
                let task = self.api.update_task(&task_id, &request).await?;
                refresh_tasks(&*self.api, &self.store, &task.run_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::DeleteTask { task_id } => {
                let task = self.api.delete_task(&task_id).await?;
                refresh_tasks(&*self.api, &self.store, &task.run_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CreateAgentDefinition { definition } => {
                self.api.create_agent_definition(&definition).await?;
                refresh_agent_definitions(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::ReplaceAgentDefinition {
                definition_id,
                definition,
            } => {
                self.api
                    .replace_agent_definition(&definition_id, &definition)
                    .await?;
                refresh_agent_definitions(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::RetireAgentDefinition { definition_id } => {
                self.api.retire_agent_definition(&definition_id).await?;
                refresh_agent_definitions(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::LoadAgentDefinition { definition_id } => {
                let definition = self.api.get_agent_definition(&definition_id).await?;
                self.store
                    .apply(StateUpdate::AgentDefinitionLoaded(Box::new(definition)))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::DiscoverModels { provider } => {
                let values = self.api.discover_models(&provider).await?;
                self.store
                    .apply(StateUpdate::DiscoveredModelsLoaded { provider, values })?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::RegisterModel { request } => {
                let value = self.api.register_model(&request).await?;
                self.store.apply(StateUpdate::ModelLoaded(value))?;
                refresh_model_catalog_best_effort(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateModel {
                provider,
                model,
                request,
            } => {
                let value = self.api.update_model(&provider, &model, &request).await?;
                self.store.apply(StateUpdate::ModelLoaded(value))?;
                refresh_model_catalog_best_effort(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::RemoveModel { provider, model } => {
                let receipt = self.api.remove_model(&provider, &model).await?;
                if receipt.removed {
                    self.store.apply(StateUpdate::ModelRemoved {
                        provider: receipt.provider,
                        model: receipt.model,
                    })?;
                }
                refresh_model_catalog_best_effort(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::RefreshModel { provider, model } => {
                let value = self.api.refresh_model(&provider, &model).await?;
                self.store.apply(StateUpdate::ModelLoaded(value))?;
                refresh_model_catalog_best_effort(&*self.api, &self.store).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::LoadModelHealth => {
                self.store.apply(StateUpdate::ModelHealthLoaded(
                    self.api.model_health().await?,
                ))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::LoadModelLeases => {
                self.store.apply(StateUpdate::ModelLeasesLoaded(
                    self.api.model_leases().await?,
                ))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::SetToolEnabled { tool_name, enabled } => {
                self.api
                    .update_tool(&tool_name, &UpdateTool { enabled })
                    .await?;
                let values = self.api.list_tools().await?;
                self.store.apply(StateUpdate::ToolsLoaded(values))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CreateSchedule {
                workspace_id,
                request,
            } => {
                self.api.create_schedule(&workspace_id, &request).await?;
                refresh_schedules(&*self.api, &self.store, &workspace_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CreateKnowledgeBase {
                workspace_id,
                request,
            } => {
                let created = self
                    .api
                    .create_knowledge_base(&workspace_id, &request)
                    .await?;
                let mut values: Vec<_> = self
                    .store
                    .snapshot()?
                    .knowledge_bases
                    .into_values()
                    .filter(|value| value.workspace_id == workspace_id && value.id != created.id)
                    .collect();
                values.push(created);
                self.store.apply(StateUpdate::KnowledgeBasesLoaded {
                    workspace_id,
                    values,
                })?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateKnowledgeBase {
                knowledge_base_id,
                request,
            } => {
                let updated = self
                    .api
                    .update_knowledge_base(&knowledge_base_id, &request)
                    .await?;
                let workspace_id = updated.workspace_id.clone();
                let mut values: Vec<_> = self
                    .store
                    .snapshot()?
                    .knowledge_bases
                    .into_values()
                    .filter(|value| value.workspace_id == workspace_id && value.id != updated.id)
                    .collect();
                values.push(updated);
                self.store.apply(StateUpdate::KnowledgeBasesLoaded {
                    workspace_id,
                    values,
                })?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateSchedule {
                schedule_id,
                request,
            } => {
                let schedule = self.api.update_schedule(&schedule_id, &request).await?;
                refresh_schedules(&*self.api, &self.store, &schedule.workspace_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::ArchiveSchedule { schedule_id } => {
                let schedule = self.api.archive_schedule(&schedule_id).await?;
                refresh_schedules(&*self.api, &self.store, &schedule.workspace_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::SetScheduleEnabled {
                schedule_id,
                enabled,
            } => {
                let schedule = self.api.set_schedule_enabled(&schedule_id, enabled).await?;
                refresh_schedules(&*self.api, &self.store, &schedule.workspace_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::RunScheduleNow { schedule_id } => {
                let run = self.api.run_schedule_now(&schedule_id).await?;
                refresh_workspace(&*self.api, &self.store, &run.workspace_id, None).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::LoadWorkspaceGit {
                workspace_id,
                diff_query,
            } => {
                let (status, diff) = tokio::try_join!(
                    self.api.workspace_git_status(&workspace_id),
                    self.api.workspace_git_diff(&workspace_id, &diff_query),
                )?;
                self.store
                    .apply(StateUpdate::WorkspaceGitStatusLoaded(status))?;
                self.store
                    .apply(StateUpdate::WorkspaceGitDiffLoaded(diff))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::VerifyEventChain { run_id } => {
                let value = self.api.verify_event_chain(&run_id).await?;
                self.store
                    .apply(StateUpdate::EventChainStatusLoaded { run_id, value })?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::OpenFile { workspace_id, path } => {
                let contents = self.api.read_file(&workspace_id, &path).await?;
                let (content, truncated) = bounded_text(&contents.content, 128 * 1024);
                self.store
                    .apply(StateUpdate::ResourceLoaded(ResourceContent::File {
                        workspace_id,
                        path: contents.path,
                        content,
                        truncated,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::WriteFile {
                workspace_id,
                request,
            } => {
                let path = request.path.clone();
                let value = self.api.write_file(&workspace_id, &request).await?;
                self.store.apply(StateUpdate::FileEntryLoaded {
                    workspace_id: workspace_id.clone(),
                    value,
                })?;
                refresh_files_best_effort(&*self.api, &self.store, &workspace_id).await?;
                refresh_file_content_best_effort(&*self.api, &self.store, &workspace_id, &path)
                    .await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::DeleteFile { workspace_id, path } => {
                let receipt = self.api.delete_file(&workspace_id, &path).await?;
                if receipt.deleted {
                    self.store.apply(StateUpdate::FileDeleted {
                        workspace_id: workspace_id.clone(),
                        path: receipt.path,
                    })?;
                }
                refresh_files_best_effort(&*self.api, &self.store, &workspace_id).await?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UploadFile {
                workspace_id,
                request,
            } => {
                let content = self.read_local_source(request.source_path.clone()).await?;
                let bytes = transfer_size(&content);
                let value = self
                    .api
                    .upload_file(
                        &workspace_id,
                        &request.filename,
                        &request.target_dir,
                        request.overwrite,
                        &request.media_type,
                        content,
                    )
                    .await?;
                let remote_target = value.path.clone();
                self.store.apply(StateUpdate::FileEntryLoaded {
                    workspace_id: workspace_id.clone(),
                    value,
                })?;
                refresh_files_best_effort(&*self.api, &self.store, &workspace_id).await?;
                refresh_file_content_best_effort(
                    &*self.api,
                    &self.store,
                    &workspace_id,
                    &remote_target,
                )
                .await?;
                self.store
                    .apply(StateUpdate::TransferCompleted(TransferRecord {
                        kind: TransferKind::FileUpload,
                        remote_target,
                        local_path: request.source_path,
                        bytes,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::DownloadFile {
                workspace_id,
                path,
                destination,
            } => {
                let content = self.api.download_file(&workspace_id, &path).await?;
                let bytes = transfer_size(&content);
                self.write_local_destination(
                    destination.path.clone(),
                    content,
                    destination.overwrite,
                )
                .await?;
                self.store
                    .apply(StateUpdate::TransferCompleted(TransferRecord {
                        kind: TransferKind::FileDownload,
                        remote_target: path,
                        local_path: destination.path,
                        bytes,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::ExportWorkspaceArchive {
                workspace_id,
                destination,
            } => {
                let content = self.api.download_workspace_archive(&workspace_id).await?;
                let bytes = transfer_size(&content);
                self.write_local_destination(
                    destination.path.clone(),
                    content,
                    destination.overwrite,
                )
                .await?;
                self.store
                    .apply(StateUpdate::TransferCompleted(TransferRecord {
                        kind: TransferKind::WorkspaceArchive,
                        remote_target: workspace_id.to_string(),
                        local_path: destination.path,
                        bytes,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::OpenArtifact { artifact_id } => {
                let artifact = self
                    .store
                    .snapshot()?
                    .artifacts
                    .get(&artifact_id)
                    .cloned()
                    .ok_or_else(|| {
                        EffectError::Protocol(format!(
                            "artifact {} is not present in the selected projection",
                            artifact_id
                        ))
                    })?;
                let bytes = self.api.preview_artifact(&artifact_id).await?;
                if let Ok(value) = self.api.artifact_state(&artifact_id).await {
                    self.store.apply(StateUpdate::ArtifactStateLoaded(value))?;
                }
                let (preview_text, truncated) =
                    bounded_artifact_preview(&artifact.media_type, &bytes, 128 * 1024);
                self.store
                    .apply(StateUpdate::ResourceLoaded(ResourceContent::Artifact {
                        artifact_id,
                        name: artifact.name,
                        media_type: artifact.media_type,
                        preview_text,
                        size_bytes: artifact.size_bytes,
                        truncated,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CreateArtifact {
                workspace_id,
                request,
            } => {
                let value = self.api.create_artifact(&workspace_id, &request).await?;
                self.store.apply(StateUpdate::ArtifactLoaded(value))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::LoadArtifactState { artifact_id } => {
                let value = self.api.artifact_state(&artifact_id).await?;
                self.store.apply(StateUpdate::ArtifactStateLoaded(value))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateArtifactState {
                artifact_id,
                request,
            } => {
                let value = self
                    .api
                    .update_artifact_state(&artifact_id, &request)
                    .await?;
                self.store.apply(StateUpdate::ArtifactStateLoaded(value))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::CommitArtifactState {
                artifact_id,
                request,
            } => {
                let value = self
                    .api
                    .commit_artifact_state(&artifact_id, &request)
                    .await?;
                self.store.apply(StateUpdate::ArtifactStateLoaded(value))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::DownloadArtifact {
                artifact_id,
                destination,
            } => {
                let content = self.api.download_artifact(&artifact_id).await?;
                let bytes = transfer_size(&content);
                self.write_local_destination(
                    destination.path.clone(),
                    content,
                    destination.overwrite,
                )
                .await?;
                self.store
                    .apply(StateUpdate::TransferCompleted(TransferRecord {
                        kind: TransferKind::ArtifactDownload,
                        remote_target: artifact_id.to_string(),
                        local_path: destination.path,
                        bytes,
                    }))?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateInference {
                run_id,
                model_profile,
                model_selection,
            } => {
                let run = self
                    .api
                    .update_run_model(
                        &run_id,
                        &UpdateRunModel {
                            model_profile,
                            model_selection,
                        },
                    )
                    .await?;
                let runs = self.api.list_runs(&run.workspace_id).await?;
                self.store.apply(StateUpdate::RunsLoaded {
                    workspace_id: run.workspace_id,
                    values: runs,
                })?;
                Ok(EffectCompletion::Finished)
            }
            DesktopAction::UpdateLocalPreferences { preferences } => {
                if let Some(persistence) = self.persistence.as_ref() {
                    let mut stored = persistence.load_preferences()?;
                    stored.endpoint = preferences.endpoint.clone();
                    stored.theme_id = preferences.theme_id.clone();
                    stored.layout_id = preferences.layout_id.clone();
                    stored.density_id = preferences.density_id.clone();
                    stored.notifications_enabled = preferences.notifications_enabled;
                    stored.log_level = preferences.log_level.clone();
                    persistence.save_preferences(&stored)?;
                }
                self.store
                    .apply(StateUpdate::LocalPreferencesLoaded(preferences))?;
                Ok(EffectCompletion::Finished)
            }
        }
    }

    fn persist_selection(&self) {
        let Some(persistence) = self.persistence.as_ref() else {
            return;
        };
        let Ok(_write) = self.persistence_write.lock() else {
            return;
        };
        let (Ok(model), Ok(mut session)) = (self.store.snapshot(), persistence.load_session())
        else {
            return;
        };
        session.selection = SelectionState::from_model(&model);
        let _ = persistence.save_session(&session);
    }

    /// Persists final window placement together with the latest selection under the same lock as
    /// background selection writes, preventing an older queued write from winning at shutdown.
    pub fn persist_session(&self, mut session: DesktopSession) -> Result<(), EffectError> {
        let Some(persistence) = self.persistence.as_ref() else {
            return Ok(());
        };
        let _write = self
            .persistence_write
            .lock()
            .map_err(|_| EffectError::PersistenceLock)?;
        session.selection = SelectionState::from_model(&self.store.snapshot()?);
        persistence.save_session(&session)?;
        Ok(())
    }
}

async fn hydrate_created_run(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run: &desktop_api::Run,
) -> Result<(), EffectError> {
    let _ = refresh_run_projections(api, store, run, Some(&run.id)).await?;
    Ok(())
}

async fn refresh_tasks(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    run_id: &RunId,
) -> Result<(), EffectError> {
    let values = api.list_tasks(run_id).await?;
    store.apply(StateUpdate::TasksLoaded {
        run_id: run_id.clone(),
        values,
    })?;
    Ok(())
}

async fn refresh_agent_definitions(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
) -> Result<(), EffectError> {
    store.apply(StateUpdate::AgentDefinitionsLoaded(
        api.list_agent_definitions().await?,
    ))?;
    Ok(())
}

async fn refresh_schedules(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    workspace_id: &WorkspaceId,
) -> Result<(), EffectError> {
    store.apply(StateUpdate::SchedulesLoaded {
        workspace_id: workspace_id.clone(),
        values: api.list_schedules(workspace_id, false).await?,
    })?;
    Ok(())
}

async fn refresh_files_best_effort(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    workspace_id: &WorkspaceId,
) -> Result<(), EffectError> {
    match api.list_files(workspace_id, "").await {
        Ok(values) => {
            store.apply(StateUpdate::FilesLoaded {
                workspace_id: workspace_id.clone(),
                values,
            })?;
        }
        Err(error) => mark_resource_stale(
            store,
            ResourceClass::Files,
            format!("file mutation succeeded; catalog refresh failed: {error}"),
        )?,
    }
    Ok(())
}

async fn refresh_file_content_best_effort(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
    workspace_id: &WorkspaceId,
    path: &str,
) -> Result<(), EffectError> {
    let selected = matches!(
        &store.snapshot()?.open_resource,
        Some(desktop_state::OpenResource::File {
            workspace_id: open_workspace,
            path: open_path,
        }) if open_workspace == workspace_id && open_path == path
    );
    if !selected {
        return Ok(());
    }
    match api.read_file(workspace_id, path).await {
        Ok(contents) => {
            let (content, truncated) = bounded_text(&contents.content, 128 * 1024);
            store.apply(StateUpdate::ResourceLoaded(ResourceContent::File {
                workspace_id: workspace_id.clone(),
                path: contents.path,
                content,
                truncated,
            }))?;
        }
        Err(error) => mark_resource_stale(
            store,
            ResourceClass::Files,
            format!("file mutation succeeded; open content refresh failed: {error}"),
        )?,
    }
    Ok(())
}

async fn refresh_model_catalog_best_effort(
    api: &(dyn PuntyApi + Send + Sync),
    store: &DesktopStore,
) -> Result<(), EffectError> {
    let (models, providers, health, leases) = tokio::join!(
        api.list_models(),
        api.list_model_providers(),
        api.model_health(),
        api.model_leases(),
    );
    match models {
        Ok(values) => {
            store.apply(StateUpdate::ModelsLoaded(values))?;
        }
        Err(error) => mark_resource_stale(
            store,
            ResourceClass::Models,
            format!("model mutation succeeded; catalog refresh failed: {error}"),
        )?,
    }
    match providers {
        Ok(values) => {
            store.apply(StateUpdate::ModelProvidersLoaded(values))?;
        }
        Err(error) => mark_resource_stale(
            store,
            ResourceClass::ModelProviders,
            format!("model mutation succeeded; provider refresh failed: {error}"),
        )?,
    }
    match health {
        Ok(values) => {
            store.apply(StateUpdate::ModelHealthLoaded(values))?;
        }
        Err(error) => mark_resource_stale(
            store,
            ResourceClass::ModelHealth,
            format!("model mutation succeeded; health refresh failed: {error}"),
        )?,
    }
    match leases {
        Ok(value) => {
            store.apply(StateUpdate::ModelLeasesLoaded(value))?;
        }
        Err(error) => mark_resource_stale(
            store,
            ResourceClass::ModelLeases,
            format!("model mutation succeeded; lease refresh failed: {error}"),
        )?,
    }
    Ok(())
}

fn transfer_size(content: &[u8]) -> u64 {
    u64::try_from(content.len()).unwrap_or(u64::MAX)
}

impl ActionDispatcher for EffectCoordinator {
    fn dispatch(&self, action: DesktopAction) -> Result<ActionId, DispatchError> {
        let operation = action.operation_identity();
        if let Err(error) = self.store.apply_local_action(&action) {
            let error = dispatch_error(error);
            let _ = self.store.apply(StateUpdate::DispatchFailed {
                operation,
                reason: error.message.clone(),
            });
            self.invalidation.invalidate();
            return Err(error);
        }
        if let Ok(mut selected_run) = self.selected_run.lock() {
            match &action {
                DesktopAction::SelectWorkspace { .. } => *selected_run = None,
                DesktopAction::SelectRun { run_id } => *selected_run = Some(run_id.clone()),
                _ => {}
            }
        }
        self.invalidation.invalidate();
        if matches!(
            &action,
            DesktopAction::SelectWorkspace { .. } | DesktopAction::SelectRun { .. }
        ) {
            self.streams.stop();
        }
        let persistence = self.clone();
        let _persistence_task = self
            .runtime
            .spawn_blocking(move || persistence.persist_selection());
        let sequence = self.next_id.fetch_add(1, Ordering::Relaxed);
        let id = ActionId::new(format!("desktop-action-{sequence:016x}"));
        if is_local_only(&action) {
            return Ok(id);
        }
        if let Err(error) = self.store.apply(StateUpdate::ActionPending {
            id: id.clone(),
            action: action.clone(),
        }) {
            let error = dispatch_error(error);
            let _ = self.store.apply(StateUpdate::DispatchFailed {
                operation,
                reason: error.message.clone(),
            });
            self.invalidation.invalidate();
            return Err(error);
        }
        self.invalidation.invalidate();
        let coordinator = self.clone();
        let action_id = id.clone();
        let _effect_task = self.runtime.spawn(async move {
            match coordinator.execute(action).await {
                Ok(EffectCompletion::Finished) => {
                    let _ = coordinator
                        .store
                        .apply(StateUpdate::ActionFinished(action_id));
                    coordinator.invalidation.invalidate();
                    let persistence = coordinator.clone();
                    let _persistence_task = coordinator
                        .runtime
                        .spawn_blocking(move || persistence.persist_selection());
                }
                Ok(EffectCompletion::AwaitingCanonicalEvent {
                    run_id,
                    after_sequence,
                }) => {
                    let _ = coordinator
                        .store
                        .apply(StateUpdate::ActionAwaitingEvent(action_id.clone()));
                    coordinator.invalidation.invalidate();
                    coordinator
                        .finish_after_canonical_progress(action_id, run_id, after_sequence)
                        .await;
                }
                Err(error) => {
                    let _ = coordinator.store.apply(StateUpdate::ActionFailed {
                        id: action_id,
                        reason: error.to_string(),
                    });
                    coordinator.invalidation.invalidate();
                }
            }
        });
        Ok(id)
    }
}

impl EffectCoordinator {
    async fn finish_after_canonical_progress(
        &self,
        action_id: ActionId,
        run_id: RunId,
        after_sequence: u64,
    ) {
        self.finish_after_canonical_progress_with_timeout(
            action_id,
            run_id,
            after_sequence,
            CANONICAL_CONFIRMATION_TIMEOUT,
        )
        .await;
    }

    async fn finish_after_canonical_progress_with_timeout(
        &self,
        action_id: ActionId,
        run_id: RunId,
        after_sequence: u64,
        timeout: Duration,
    ) {
        let confirmation = tokio::time::timeout(timeout, async {
            loop {
                if self
                    .selected_run
                    .lock()
                    .map_or(true, |selected| selected.as_ref() != Some(&run_id))
                {
                    return Err("run selection changed before canonical confirmation".to_owned());
                }
                match self.store.event_cursor(&run_id) {
                    Ok(cursor) if cursor > after_sequence => return Ok(()),
                    Err(error) => return Err(error.to_string()),
                    _ => tokio::time::sleep(CANONICAL_CONFIRMATION_POLL_INTERVAL).await,
                }
            }
        })
        .await;
        let update = match confirmation {
            Ok(Ok(())) => StateUpdate::ActionFinished(action_id),
            Ok(Err(reason)) => StateUpdate::ActionFailed {
                id: action_id,
                reason,
            },
            Err(_) => StateUpdate::ActionFailed {
                id: action_id,
                reason: format!(
                    "canonical confirmation timed out after {} seconds",
                    timeout.as_secs_f64()
                ),
            },
        };
        let _ = self.store.apply(update);
        self.invalidation.invalidate();
    }
}

fn is_local_only(action: &DesktopAction) -> bool {
    matches!(
        action,
        DesktopAction::SelectAgent { .. }
            | DesktopAction::UpdateTurnPreferences { .. }
            | DesktopAction::SwitchConfigPage { .. }
            | DesktopAction::CloseResource
    )
}

fn bounded_text(value: &str, max_bytes: usize) -> (String, bool) {
    if value.len() <= max_bytes {
        return (value.to_owned(), false);
    }
    let mut end = max_bytes.min(value.len());
    while end > 0 && !value.is_char_boundary(end) {
        end -= 1;
    }
    (format!("{}\n… preview truncated …", &value[..end]), true)
}

fn bounded_artifact_preview(
    media_type: &str,
    bytes: &[u8],
    max_bytes: usize,
) -> (Option<String>, bool) {
    let media_type = media_type.split(';').next().unwrap_or(media_type).trim();
    let textual = media_type.starts_with("text/")
        || matches!(
            media_type,
            "application/json"
                | "application/javascript"
                | "application/xml"
                | "application/xhtml+xml"
                | "image/svg+xml"
        );
    if !textual {
        return (None, false);
    }
    let end = bytes.len().min(max_bytes);
    let decoded = String::from_utf8_lossy(&bytes[..end]);
    let (mut value, text_truncated) = bounded_text(&decoded, max_bytes);
    let truncated = bytes.len() > end || text_truncated;
    if truncated && !value.ends_with("… preview truncated …") {
        value.push_str("\n… preview truncated …");
    }
    (Some(value), truncated)
}

fn dispatch_error(error: impl ToString) -> DispatchError {
    DispatchError {
        message: error.to_string(),
    }
}

enum EffectCompletion {
    Finished,
    AwaitingCanonicalEvent { run_id: RunId, after_sequence: u64 },
}

#[derive(Debug, Error)]
pub enum EffectError {
    #[error(transparent)]
    Api(#[from] ApiError),
    #[error(transparent)]
    Store(#[from] StoreError),
    #[error(transparent)]
    Sync(#[from] SyncError),
    #[error(transparent)]
    Persistence(#[from] PersistenceError),
    #[error(transparent)]
    Transfer(#[from] FileTransferError),
    #[error("local transfer task failed: {0}")]
    TransferTask(String),
    #[error("desktop persistence write lock was poisoned")]
    PersistenceLock,
    #[error("canonical event protocol violation: {0}")]
    Protocol(String),
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use desktop_api::{
        Actor, AggregateRef, CommandReceipt, CommitArtifactState, CreateArtifact, CreateRun,
        CreateWorkspace, EventEnvelope, EventId, EventKind, FileContents, InteractionMode,
        JsonObject, MockFixture, MockPuntyApi, RegisterModel, Run, RunState, SendMessage, Task,
        UpdateArtifactState, UpdateModel, UpdateWorkspace, Workspace, WorkspaceGitDiff,
        WorkspaceGitDiffQuery, WorkspaceGitStatus, WorkspaceState, WriteFile,
    };
    use desktop_state::{
        DesktopReadModel, FileTransferDestination, FileUploadRequest, LocalPreferences,
        OpenResource, ResourceContent, TransferKind,
    };

    use super::*;
    use crate::XdgPaths;

    #[derive(Default)]
    struct MemoryFileTransfers {
        sources: Mutex<BTreeMap<String, Vec<u8>>>,
        destinations: Mutex<BTreeMap<String, Vec<u8>>>,
    }

    impl MemoryFileTransfers {
        fn add_source(&self, path: &str, content: &[u8]) {
            self.sources
                .lock()
                .expect("source lock")
                .insert(path.to_owned(), content.to_vec());
        }

        fn destination(&self, path: &str) -> Option<Vec<u8>> {
            self.destinations
                .lock()
                .expect("destination lock")
                .get(path)
                .cloned()
        }
    }

    impl DesktopFileTransfers for MemoryFileTransfers {
        fn read_source(&self, path: &str) -> Result<Vec<u8>, FileTransferError> {
            self.sources
                .lock()
                .map_err(|_| FileTransferError::InvalidPath("source lock poisoned".into()))?
                .get(path)
                .cloned()
                .ok_or_else(|| FileTransferError::InvalidPath(path.to_owned()))
        }

        fn write_destination(
            &self,
            path: &str,
            content: &[u8],
            overwrite: bool,
        ) -> Result<(), FileTransferError> {
            let mut destinations = self
                .destinations
                .lock()
                .map_err(|_| FileTransferError::InvalidPath("destination lock poisoned".into()))?;
            if !overwrite && destinations.contains_key(path) {
                return Err(FileTransferError::InvalidPath(format!(
                    "destination already exists: {path}"
                )));
            }
            destinations.insert(path.to_owned(), content.to_vec());
            Ok(())
        }
    }

    #[test]
    fn environment_credential_debug_is_redacted() {
        let provider = EnvironmentCredentialProvider::new("PUNTY_TEST_TOKEN").expect("provider");
        let debug = format!("{provider:?}");
        assert!(debug.contains("[REDACTED]"));
        assert!(!debug.contains("Bearer "));
        assert!(EnvironmentCredentialProvider::new("bad-name").is_err());
    }

    #[test]
    fn send_message_is_issued_exactly_once_and_waits_for_canonical_evidence() {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let run_id = RunId::new("run_test");
        let api = Arc::new(MockPuntyApi::new(MockFixture::minimal()));
        api.push_response(
            "send_message",
            Ok(&CommandReceipt {
                accepted: true,
                run_id: run_id.clone(),
                queued_at: "2026-08-10T00:00:00Z".into(),
                extra: JsonObject::new(),
            }),
        )
        .expect("script");
        let store = Arc::new(DesktopStore::new(DesktopReadModel::default()));
        store
            .apply_local_action(&DesktopAction::SelectRun {
                run_id: run_id.clone(),
            })
            .expect("select run");
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            api.clone(),
            Arc::clone(&store),
            None,
        );
        let id = coordinator
            .dispatch(DesktopAction::SendMessage {
                run_id,
                request: SendMessage {
                    idempotency_key: "desktop-command-0001".into(),
                    content: "once".into(),
                    mode: InteractionMode::Discuss,
                    addressed_agent_id: None,
                    model_profile_override: None,
                    reasoning_effort: None,
                },
            })
            .expect("dispatch");
        runtime.block_on(async {
            for _ in 0..100 {
                if store
                    .snapshot()
                    .expect("snapshot")
                    .pending_actions
                    .get(&id)
                    .is_some_and(|pending| {
                        matches!(
                            pending.state,
                            desktop_state::PendingState::AwaitingCanonicalEvent
                        )
                    })
                {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            panic!("action did not reach awaiting-event state");
        });
        let commands = api.commands().expect("commands");
        assert_eq!(commands.len(), 1);
        assert_eq!(commands[0].operation, "send_message");
    }

    #[test]
    fn canonical_confirmation_has_a_bounded_visible_failure() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let run_id = RunId::new("run_timeout");
        let action = DesktopAction::SendMessage {
            run_id: run_id.clone(),
            request: SendMessage {
                idempotency_key: "timeout-command".into(),
                content: "wait for evidence".into(),
                mode: InteractionMode::Discuss,
                addressed_agent_id: None,
                model_profile_override: None,
                reasoning_effort: None,
            },
        };
        let action_id = ActionId::new("action_timeout");
        let store = Arc::new(DesktopStore::default());
        store
            .apply_local_action(&DesktopAction::SelectRun {
                run_id: run_id.clone(),
            })
            .expect("select run");
        store
            .apply(StateUpdate::ActionPending {
                id: action_id.clone(),
                action,
            })
            .expect("pending");
        store
            .apply(StateUpdate::ActionAwaitingEvent(action_id.clone()))
            .expect("awaiting event");
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            Arc::new(MockPuntyApi::new(MockFixture::minimal())),
            Arc::clone(&store),
            None,
        );

        runtime.block_on(coordinator.finish_after_canonical_progress_with_timeout(
            action_id.clone(),
            run_id,
            0,
            Duration::from_millis(10),
        ));

        let model = store.snapshot().expect("snapshot");
        let pending = model.pending_actions.get(&action_id).expect("retained");
        assert!(matches!(
            &pending.state,
            desktop_state::PendingState::Failed { reason }
                if reason.contains("canonical confirmation timed out")
        ));
    }

    #[test]
    fn local_preferences_never_create_a_pending_backend_command() {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let api = Arc::new(MockPuntyApi::new(MockFixture::minimal()));
        let store = Arc::new(DesktopStore::default());
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            api.clone(),
            Arc::clone(&store),
            None,
        );
        let notifications = Arc::new(AtomicU64::new(0));
        let observed = Arc::clone(&notifications);
        let _subscription = coordinator.invalidation().subscribe(Arc::new(move || {
            observed.fetch_add(1, Ordering::Relaxed);
        }));
        coordinator
            .dispatch(DesktopAction::UpdateTurnPreferences {
                run_id: RunId::new("run_test"),
                mode: Some(InteractionMode::Review),
                model_profile_override: None,
                reasoning_effort: None,
            })
            .expect("dispatch");
        assert!(
            store
                .snapshot()
                .expect("snapshot")
                .pending_actions
                .is_empty()
        );
        assert!(api.commands().expect("commands").is_empty());
        assert_eq!(notifications.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn create_workspace_selects_the_authoritative_response_on_an_empty_backend() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace = Workspace {
            id: WorkspaceId::new("ws_first"),
            name: "First workspace".into(),
            root_path: "/managed/first".into(),
            state: WorkspaceState::new("active"),
            version: 1,
            created_at: "2026-08-10T00:00:00Z".into(),
            updated_at: "2026-08-10T00:00:00Z".into(),
            extra: JsonObject::new(),
        };
        let api = Arc::new(MockPuntyApi::new(MockFixture::minimal()));
        api.push_response("create_workspace", Ok(&workspace))
            .expect("script");
        let store = Arc::new(DesktopStore::default());
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            api.clone(),
            Arc::clone(&store),
            None,
        );

        runtime
            .block_on(coordinator.execute(DesktopAction::CreateWorkspace {
                request: CreateWorkspace {
                    name: workspace.name.clone(),
                    root_path: None,
                },
            }))
            .expect("create workspace");

        let model = store.snapshot().expect("snapshot");
        assert_eq!(model.selected_workspace_id.as_ref(), Some(&workspace.id));
        assert_eq!(model.selected_run_id, None);
        assert_eq!(model.workspaces.get(&workspace.id), Some(&workspace));
        assert_eq!(
            api.commands().expect("commands")[0].operation,
            "create_workspace"
        );
    }

    #[test]
    fn workspace_event_chain_and_agent_definition_contracts_are_projected() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let api = Arc::new(MockPuntyApi::new(MockFixture::operable()));
        let store = Arc::new(DesktopStore::default());
        let coordinator =
            EffectCoordinator::new(runtime.handle().clone(), api, Arc::clone(&store), None);
        let workspace_id = WorkspaceId::new("ws_mock_primary");
        let run_id = RunId::new("run_mock_primary");

        runtime
            .block_on(coordinator.execute(DesktopAction::UpdateWorkspace {
                workspace_id: workspace_id.clone(),
                request: UpdateWorkspace {
                    name: Some("Renamed by desktop".into()),
                    state: None,
                },
            }))
            .expect("update workspace");
        runtime
            .block_on(coordinator.execute(DesktopAction::ArchiveWorkspace {
                workspace_id: workspace_id.clone(),
            }))
            .expect("archive workspace");
        runtime
            .block_on(coordinator.execute(DesktopAction::VerifyEventChain {
                run_id: run_id.clone(),
            }))
            .expect("verify event chain");
        runtime
            .block_on(coordinator.execute(DesktopAction::LoadAgentDefinition {
                definition_id: desktop_api::AgentDefinitionId::new("agentdef_mock_root"),
            }))
            .expect("load definition");

        let model = store.snapshot().expect("snapshot");
        let workspace = model.workspaces.get(&workspace_id).expect("workspace");
        assert_eq!(workspace.name, "Renamed by desktop");
        assert_eq!(workspace.state.as_str(), "archived");
        assert!(model.event_chain_statuses[&run_id].valid);
        assert!(model.event_chain_statuses[&run_id].latest_sequence > 0);
        assert_eq!(model.agent_definitions.len(), 1);
        assert_eq!(model.agent_definitions[0].name, "root-architect");
        assert_eq!(
            model.resource_state(ResourceClass::EventChain),
            Some(&ResourceState::Ready)
        );
    }

    #[test]
    fn model_administration_discovery_health_and_leases_are_authoritative() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let api = Arc::new(MockPuntyApi::new(MockFixture::operable()));
        let store = Arc::new(DesktopStore::default());
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            api.clone(),
            Arc::clone(&store),
            None,
        );

        runtime
            .block_on(coordinator.execute(DesktopAction::DiscoverModels {
                provider: "mock".into(),
            }))
            .expect("discover models");
        runtime
            .block_on(coordinator.execute(DesktopAction::RegisterModel {
                request: RegisterModel {
                    provider: "mock".into(),
                    model: "secondary".into(),
                    profiles: vec!["logical/general".into()],
                    capabilities: vec!["text".into()],
                    context_tokens: 32_000,
                    priority: 10,
                    cost_input_per_million: 0.0,
                    cost_output_per_million: 0.0,
                    metadata: JsonObject::new(),
                },
            }))
            .expect("register model");
        runtime
            .block_on(coordinator.execute(DesktopAction::UpdateModel {
                provider: "mock".into(),
                model: "secondary".into(),
                request: UpdateModel {
                    enabled: Some(false),
                    priority: Some(20),
                    ..UpdateModel::default()
                },
            }))
            .expect("update model");
        assert!(
            store
                .snapshot()
                .expect("snapshot")
                .models
                .iter()
                .any(|value| value.model == "secondary" && !value.enabled && value.priority == 20)
        );
        runtime
            .block_on(coordinator.execute(DesktopAction::RefreshModel {
                provider: "mock".into(),
                model: "secondary".into(),
            }))
            .expect("refresh model");
        runtime
            .block_on(coordinator.execute(DesktopAction::LoadModelHealth))
            .expect("model health");
        runtime
            .block_on(coordinator.execute(DesktopAction::LoadModelLeases))
            .expect("model leases");
        runtime
            .block_on(coordinator.execute(DesktopAction::RemoveModel {
                provider: "mock".into(),
                model: "secondary".into(),
            }))
            .expect("remove model");

        let model = store.snapshot().expect("snapshot");
        assert_eq!(model.discovered_models["mock"].len(), 1);
        assert!(!model.models.iter().any(|value| value.model == "secondary"));
        assert_eq!(model.model_health.len(), 1);
        assert_eq!(
            model
                .model_leases
                .as_ref()
                .and_then(|value| value.get("capacity"))
                .and_then(serde_json::Value::as_u64),
            Some(1)
        );
        let operations: Vec<_> = api
            .commands()
            .expect("commands")
            .into_iter()
            .map(|value| value.operation)
            .collect();
        assert!(operations.contains(&"register_model".into()));
        assert!(operations.contains(&"update_model".into()));
        assert!(operations.contains(&"refresh_model".into()));
        assert!(operations.contains(&"remove_model".into()));
    }

    #[test]
    fn model_request_events_can_reconcile_the_authoritative_lease_projection() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let fixture = MockFixture::operable();
        let run = fixture.runs[0].clone();
        let api = MockPuntyApi::new(fixture);
        let store = DesktopStore::default();
        store
            .apply(StateUpdate::RunsLoaded {
                workspace_id: run.workspace_id.clone(),
                values: vec![run.clone()],
            })
            .expect("run projection");
        store
            .apply_local_action(&DesktopAction::SelectRun {
                run_id: run.id.clone(),
            })
            .expect("select run");

        runtime
            .block_on(reconcile_resource_classes(
                &api,
                &store,
                &run.id,
                &BTreeSet::from([ResourceClass::ModelLeases]),
            ))
            .expect("reconcile leases");

        let model = store.snapshot().expect("snapshot");
        assert_eq!(
            model
                .model_leases
                .as_ref()
                .and_then(|value| value.get("capacity"))
                .and_then(serde_json::Value::as_u64),
            Some(1)
        );
        assert_eq!(
            model.resource_state(ResourceClass::ModelLeases),
            Some(&ResourceState::Ready)
        );
    }

    #[test]
    fn artifact_and_file_contracts_cross_the_explicit_transfer_boundary() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let api = Arc::new(MockPuntyApi::new(MockFixture::operable()));
        let store = Arc::new(DesktopStore::default());
        let transfers = Arc::new(MemoryFileTransfers::default());
        transfers.add_source("/selected/upload.bin", b"upload-data");
        let coordinator =
            EffectCoordinator::new(runtime.handle().clone(), api, Arc::clone(&store), None)
                .with_file_transfers(transfers.clone());
        let workspace_id = WorkspaceId::new("ws_mock_primary");
        store
            .apply_local_action(&DesktopAction::OpenFile {
                workspace_id: workspace_id.clone(),
                path: "drafts/result.txt".into(),
            })
            .expect("select future file");

        runtime
            .block_on(coordinator.execute(DesktopAction::WriteFile {
                workspace_id: workspace_id.clone(),
                request: WriteFile {
                    path: "drafts/result.txt".into(),
                    content: "authoritative text".into(),
                },
            }))
            .expect("write file");
        assert!(matches!(
            store.snapshot().expect("snapshot").resource_content,
            Some(ResourceContent::File { content, .. }) if content == "authoritative text"
        ));
        runtime
            .block_on(coordinator.execute(DesktopAction::UploadFile {
                workspace_id: workspace_id.clone(),
                request: FileUploadRequest {
                    source_path: "/selected/upload.bin".into(),
                    filename: "upload.bin".into(),
                    target_dir: "uploads".into(),
                    overwrite: false,
                    media_type: "application/octet-stream".into(),
                },
            }))
            .expect("upload file");
        runtime
            .block_on(coordinator.execute(DesktopAction::DownloadFile {
                workspace_id: workspace_id.clone(),
                path: "drafts/result.txt".into(),
                destination: FileTransferDestination {
                    path: "/selected/result.txt".into(),
                    overwrite: false,
                },
            }))
            .expect("download file");
        runtime
            .block_on(coordinator.execute(DesktopAction::ExportWorkspaceArchive {
                workspace_id: workspace_id.clone(),
                destination: FileTransferDestination {
                    path: "/selected/workspace.tar".into(),
                    overwrite: false,
                },
            }))
            .expect("export workspace");
        runtime
            .block_on(coordinator.execute(DesktopAction::CreateArtifact {
                workspace_id: workspace_id.clone(),
                request: CreateArtifact {
                    name: "desktop-result.md".into(),
                    media_type: "text/markdown".into(),
                    content: "# Result".into(),
                    run_id: None,
                },
            }))
            .expect("create artifact");
        let artifact_id = store
            .snapshot()
            .expect("snapshot")
            .artifacts
            .values()
            .find(|value| value.name == "desktop-result.md")
            .expect("created artifact")
            .id
            .clone();
        runtime
            .block_on(coordinator.execute(DesktopAction::LoadArtifactState {
                artifact_id: artifact_id.clone(),
            }))
            .expect("load artifact state");
        runtime
            .block_on(coordinator.execute(DesktopAction::UpdateArtifactState {
                artifact_id: artifact_id.clone(),
                request: UpdateArtifactState {
                    patch: BTreeMap::from([("reviewed".into(), true.into())]),
                    interaction: JsonObject::new(),
                    base_revision: Some(0),
                },
            }))
            .expect("update artifact state");
        runtime
            .block_on(coordinator.execute(DesktopAction::CommitArtifactState {
                artifact_id: artifact_id.clone(),
                request: CommitArtifactState {
                    send_to_agent: false,
                    addressed_agent_id: None,
                },
            }))
            .expect("commit artifact state");
        runtime
            .block_on(coordinator.execute(DesktopAction::DownloadArtifact {
                artifact_id: artifact_id.clone(),
                destination: FileTransferDestination {
                    path: "/selected/artifact.md".into(),
                    overwrite: false,
                },
            }))
            .expect("download artifact");
        runtime
            .block_on(coordinator.execute(DesktopAction::DeleteFile {
                workspace_id: workspace_id.clone(),
                path: "drafts/result.txt".into(),
            }))
            .expect("delete file");

        assert_eq!(
            transfers.destination("/selected/result.txt"),
            Some(b"authoritative text".to_vec())
        );
        assert_eq!(
            transfers.destination("/selected/artifact.md"),
            Some(b"# Result".to_vec())
        );
        assert_eq!(
            transfers.destination("/selected/workspace.tar"),
            Some(b"mock workspace archive\n".to_vec())
        );
        let model = store.snapshot().expect("snapshot");
        assert_eq!(model.artifact_states[&artifact_id].committed_revision, 1);
        assert!(!model.artifact_states[&artifact_id].dirty);
        assert!(
            !model.workspace_files[&workspace_id]
                .iter()
                .any(|value| value.path == "drafts/result.txt")
        );
        assert!(
            model.workspace_files[&workspace_id]
                .iter()
                .any(|value| value.path == "uploads/upload.bin")
        );
        assert_eq!(
            model.last_transfer.as_ref().map(|value| value.kind),
            Some(TransferKind::ArtifactDownload)
        );
    }

    #[test]
    fn destination_failures_remain_visible_and_never_emit_a_transfer_receipt() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let api = Arc::new(MockPuntyApi::new(MockFixture::operable()));
        let store = Arc::new(DesktopStore::default());
        let transfers = Arc::new(MemoryFileTransfers::default());
        transfers
            .write_destination("/selected/existing.md", b"keep", false)
            .expect("seed destination");
        let coordinator =
            EffectCoordinator::new(runtime.handle().clone(), api, Arc::clone(&store), None)
                .with_file_transfers(transfers);
        let id = coordinator
            .dispatch(DesktopAction::DownloadFile {
                workspace_id: WorkspaceId::new("ws_mock_primary"),
                path: "README.md".into(),
                destination: FileTransferDestination {
                    path: "/selected/existing.md".into(),
                    overwrite: false,
                },
            })
            .expect("dispatch");

        runtime.block_on(async {
            for _ in 0..100 {
                if store
                    .snapshot()
                    .expect("snapshot")
                    .pending_actions
                    .get(&id)
                    .is_some_and(|pending| {
                        matches!(pending.state, desktop_state::PendingState::Failed { .. })
                    })
                {
                    return;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            panic!("transfer failure was not projected");
        });

        let model = store.snapshot().expect("snapshot");
        assert!(model.last_transfer.is_none());
        assert!(matches!(
            model.resource_state(ResourceClass::Transfers),
            Some(ResourceState::Failed { reason }) if reason.contains("already exists")
        ));
        assert!(matches!(
            model.pending_actions.get(&id).map(|value| &value.state),
            Some(desktop_state::PendingState::Failed { reason })
                if reason.contains("already exists")
        ));
    }

    #[test]
    fn bootstrap_marks_disabled_optional_capabilities_without_failing_core_hydration() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace_id = WorkspaceId::new("ws_partial");
        let mut fixture = MockFixture::minimal();
        fixture
            .capabilities
            .features
            .insert("dynamic_agents".into(), false.into());
        fixture
            .capabilities
            .features
            .insert("durable_scheduler".into(), false.into());
        fixture
            .capabilities
            .features
            .insert("named_knowledge_bases".into(), false.into());
        fixture.workspaces.push(Workspace {
            id: workspace_id.clone(),
            name: "Partial backend".into(),
            root_path: "/managed/partial".into(),
            state: WorkspaceState::new("active"),
            version: 1,
            created_at: "2026-08-10T00:00:00Z".into(),
            updated_at: "2026-08-10T00:00:00Z".into(),
            extra: JsonObject::new(),
        });
        let api = MockPuntyApi::new(fixture);
        let store = DesktopStore::default();
        let report = runtime
            .block_on(bootstrap_store(
                &api,
                &store,
                &BootstrapSelection {
                    workspace_id: Some(workspace_id.to_string()),
                    run_id: None,
                    active_agent_by_run: BTreeMap::new(),
                    config_page_id: None,
                    open_file: None,
                    open_artifact_id: None,
                },
            ))
            .expect("core bootstrap remains usable");
        assert_eq!(report.selected_workspace_id, Some(workspace_id));
        let model = store.snapshot().expect("snapshot");
        for class in [
            ResourceClass::AgentDefinitions,
            ResourceClass::Schedules,
            ResourceClass::KnowledgeBases,
        ] {
            assert!(matches!(
                model.resource_state(class),
                Some(ResourceState::Unavailable { .. })
            ));
        }
        assert_eq!(
            model.resource_state(ResourceClass::Runs),
            Some(&ResourceState::Ready)
        );
        assert_eq!(
            model.resource_state(ResourceClass::Files),
            Some(&ResourceState::Ready)
        );
    }

    #[test]
    fn create_run_selects_and_hydrates_the_authoritative_response() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace_id = WorkspaceId::new("ws_first");
        let run = Run {
            id: RunId::new("run_first"),
            workspace_id: workspace_id.clone(),
            title: "First conversation".into(),
            state: RunState::new("running"),
            root_agent: "root-architect".into(),
            root_agent_definition_id: None,
            model_profile: "logical/reasoning-large".into(),
            model_selection: None,
            budget_usd: 5.0,
            spent_usd: 0.0,
            version: 1,
            created_at: "2026-08-10T00:00:00Z".into(),
            updated_at: "2026-08-10T00:00:00Z".into(),
            extra: JsonObject::new(),
        };
        let api = Arc::new(MockPuntyApi::new(MockFixture::minimal()));
        api.push_response("create_run", Ok(&run)).expect("script");
        let store = Arc::new(DesktopStore::default());
        store
            .apply_local_action(&DesktopAction::SelectWorkspace {
                workspace_id: workspace_id.clone(),
            })
            .expect("select workspace");
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            api.clone(),
            Arc::clone(&store),
            None,
        );

        runtime
            .block_on(coordinator.execute(DesktopAction::CreateRun {
                workspace_id: workspace_id.clone(),
                request: Box::new(CreateRun {
                    title: run.title.clone(),
                    initial_message: None,
                    root_agent: run.root_agent.clone(),
                    root_agent_definition_id: None,
                    model_profile: run.model_profile.clone(),
                    budget_usd: run.budget_usd,
                }),
            }))
            .expect("create run");

        let model = store.snapshot().expect("snapshot");
        assert_eq!(model.selected_workspace_id.as_ref(), Some(&workspace_id));
        assert_eq!(model.selected_run_id.as_ref(), Some(&run.id));
        assert_eq!(model.runs.get(&run.id), Some(&run));
        assert_eq!(coordinator.streams().active_run().as_ref(), Some(&run.id));
        let commands = api.commands().expect("commands");
        assert_eq!(commands[0].operation, "create_run");
        assert_eq!(commands[0].target, workspace_id.to_string());
        coordinator.streams().stop();
    }

    #[test]
    fn open_file_retains_bounded_content_for_the_visible_resource_surface() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace_id = WorkspaceId::new("ws_resource");
        let path = "notes/évidence.txt".to_owned();
        let mut fixture = MockFixture::minimal();
        fixture.file_contents.insert(
            (workspace_id.clone(), path.clone()),
            FileContents {
                path: path.clone(),
                content: "é".repeat(70_000),
                extra: JsonObject::new(),
            },
        );
        let api = Arc::new(MockPuntyApi::new(fixture));
        let store = Arc::new(DesktopStore::default());
        store
            .apply_local_action(&DesktopAction::OpenFile {
                workspace_id: workspace_id.clone(),
                path: path.clone(),
            })
            .expect("select file");
        let coordinator =
            EffectCoordinator::new(runtime.handle().clone(), api, Arc::clone(&store), None);
        runtime
            .block_on(coordinator.execute(DesktopAction::OpenFile {
                workspace_id: workspace_id.clone(),
                path: path.clone(),
            }))
            .expect("load file");
        let model = store.snapshot().expect("snapshot");
        assert_eq!(
            model.open_resource,
            Some(OpenResource::File {
                workspace_id,
                path: path.clone(),
            })
        );
        assert!(matches!(
            model.resource_content,
            Some(ResourceContent::File {
                path: loaded_path,
                truncated: true,
                ..
            }) if loaded_path == path
        ));
    }

    #[test]
    fn conf_preferences_are_validated_persisted_and_projected() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let directory = tempfile::tempdir().expect("tempdir");
        let persistence = Arc::new(DesktopPersistence::new(XdgPaths {
            config_directory: directory.path().join("config"),
            state_directory: directory.path().join("state"),
        }));
        let store = Arc::new(DesktopStore::default());
        let coordinator = EffectCoordinator::new(
            runtime.handle().clone(),
            Arc::new(MockPuntyApi::new(MockFixture::minimal())),
            Arc::clone(&store),
            Some(Arc::clone(&persistence)),
        );
        let preferences = LocalPreferences {
            endpoint: "https://harness.example.test".into(),
            layout_id: "focus-transcript".into(),
            notifications_enabled: false,
            log_level: "debug".into(),
            ..LocalPreferences::default()
        };
        runtime
            .block_on(coordinator.execute(DesktopAction::UpdateLocalPreferences {
                preferences: preferences.clone(),
            }))
            .expect("persist preferences");
        assert_eq!(
            store.snapshot().expect("snapshot").local_preferences,
            preferences
        );
        let saved = persistence.load_preferences().expect("saved preferences");
        assert_eq!(saved.endpoint, "https://harness.example.test");
        assert_eq!(saved.layout_id, "focus-transcript");
        assert!(!saved.notifications_enabled);
        assert_eq!(saved.log_level, "debug");
    }

    #[test]
    fn workspace_git_effect_reconciles_both_backend_projections() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace_id = WorkspaceId::new("ws_git");
        let query = WorkspaceGitDiffQuery {
            staged: false,
            path: Some("src/lib.rs".into()),
            context_lines: 5,
        };
        let status = WorkspaceGitStatus {
            workspace_id: workspace_id.clone(),
            workspace_state: WorkspaceState::new("active"),
            repository: true,
            clean: false,
            branch: None,
            entries: Vec::new(),
            truncated: false,
            extra: JsonObject::new(),
        };
        let diff = WorkspaceGitDiff {
            workspace_id: workspace_id.clone(),
            workspace_state: WorkspaceState::new("active"),
            repository: true,
            diff: "@@ -1 +1 @@\n-old\n+new\n".into(),
            staged: query.staged,
            path: query.path.clone(),
            context_lines: query.context_lines,
            truncated: false,
            output_bytes: 24,
            extra: JsonObject::new(),
        };
        let mut fixture = MockFixture::minimal();
        fixture
            .workspace_git_statuses
            .insert(workspace_id.clone(), status.clone());
        fixture
            .workspace_git_diffs
            .insert((workspace_id.clone(), query.clone()), diff.clone());
        let api = Arc::new(MockPuntyApi::new(fixture));
        let store = Arc::new(DesktopStore::default());
        let coordinator =
            EffectCoordinator::new(runtime.handle().clone(), api, Arc::clone(&store), None);
        let completion = runtime
            .block_on(coordinator.execute(DesktopAction::LoadWorkspaceGit {
                workspace_id: workspace_id.clone(),
                diff_query: query.clone(),
            }))
            .expect("Git projections");
        assert!(matches!(completion, EffectCompletion::Finished));
        let model = store.snapshot().expect("snapshot");
        assert_eq!(model.git_status_for_workspace(&workspace_id), Some(&status));
        assert_eq!(
            model.git_diff_for_workspace(&workspace_id, &query),
            Some(&diff)
        );
    }

    #[test]
    fn bootstrap_loads_selected_run_projections_then_canonical_snapshot() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace_id = WorkspaceId::new("ws_bootstrap");
        let run_id = RunId::new("run_bootstrap");
        let mut fixture = MockFixture::minimal();
        fixture.workspaces.push(Workspace {
            id: workspace_id.clone(),
            name: "Bootstrap".into(),
            root_path: "/fixture".into(),
            state: WorkspaceState::new("active"),
            version: 1,
            created_at: "2026-08-10T00:00:00Z".into(),
            updated_at: "2026-08-10T00:00:00Z".into(),
            extra: JsonObject::new(),
        });
        fixture.runs.push(Run {
            id: run_id.clone(),
            workspace_id: workspace_id.clone(),
            title: "Bootstrap run".into(),
            state: RunState::new("running"),
            root_agent: "root".into(),
            root_agent_definition_id: None,
            model_profile: "logical".into(),
            model_selection: None,
            budget_usd: 1.0,
            spent_usd: 0.0,
            version: 1,
            created_at: "2026-08-10T00:00:00Z".into(),
            updated_at: "2026-08-10T00:00:00Z".into(),
            extra: JsonObject::new(),
        });
        fixture.events.insert(
            run_id.clone(),
            vec![EventEnvelope {
                event_id: EventId::new("evt_bootstrap_1"),
                event_kind: EventKind::new("run.started"),
                event_version: 1,
                sequence: 1,
                global_sequence: 1,
                occurred_at: "2026-08-10T00:00:01Z".into(),
                workspace_id: workspace_id.clone(),
                run_id: Some(run_id.clone()),
                turn_id: None,
                task_id: None,
                agent_instance_id: None,
                aggregate: AggregateRef {
                    kind: "run".into(),
                    id: run_id.to_string(),
                    extra: JsonObject::new(),
                },
                actor: Actor {
                    kind: "system".into(),
                    id: "runtime".into(),
                    extra: JsonObject::new(),
                },
                correlation_id: "corr_bootstrap".into(),
                causation_id: None,
                payload: JsonObject::new(),
                metadata: JsonObject::new(),
                previous_hash: None,
                event_hash: "fixture-hash".into(),
                extra: JsonObject::new(),
            }],
        );
        let api = MockPuntyApi::new(fixture);
        let store = DesktopStore::default();
        let report = runtime
            .block_on(bootstrap_store(
                &api,
                &store,
                &BootstrapSelection {
                    workspace_id: Some(workspace_id.to_string()),
                    run_id: Some(run_id.to_string()),
                    active_agent_by_run: BTreeMap::new(),
                    config_page_id: Some("tools".into()),
                    open_file: None,
                    open_artifact_id: None,
                },
            ))
            .expect("bootstrap");
        assert_eq!(report.selected_workspace_id, Some(workspace_id));
        assert_eq!(report.selected_run_id, Some(run_id.clone()));
        assert_eq!(report.snapshot_events, 1);
        assert_eq!(store.event_cursor(&run_id).expect("cursor"), 1);
        assert_eq!(
            store
                .snapshot()
                .expect("snapshot")
                .transcript_for_selected_run()
                .len(),
            1
        );
    }

    #[test]
    fn accepted_sse_event_reconciles_a_terse_stale_projection() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let workspace_id = WorkspaceId::new("ws_live_reconcile");
        let run_id = RunId::new("run_live_reconcile");
        let task_id = desktop_api::TaskId::new("task_live_reconcile");
        let run = Run {
            id: run_id.clone(),
            workspace_id: workspace_id.clone(),
            title: "Live reconciliation".into(),
            state: RunState::new("running"),
            root_agent: "root".into(),
            root_agent_definition_id: None,
            model_profile: "logical".into(),
            model_selection: None,
            budget_usd: 1.0,
            spent_usd: 0.0,
            version: 1,
            created_at: "2026-08-10T00:00:00Z".into(),
            updated_at: "2026-08-10T00:00:00Z".into(),
            extra: JsonObject::new(),
        };
        let task: Task = serde_json::from_value(serde_json::json!({
            "id": task_id,
            "run_id": run_id,
            "title": "Refresh me",
            "description": "The event payload is intentionally terse",
            "state": "queued",
            "assignee_agent_instance_id": null,
            "ordinal": 1,
            "version": 1,
            "created_at": "2026-08-10T00:00:00Z",
            "updated_at": "2026-08-10T00:00:00Z"
        }))
        .expect("task");
        let event = EventEnvelope {
            event_id: EventId::new("evt_live_reconcile"),
            event_kind: EventKind::new("task.created"),
            event_version: 1,
            sequence: 1,
            global_sequence: 1,
            occurred_at: "2026-08-10T00:00:01Z".into(),
            workspace_id: workspace_id.clone(),
            run_id: Some(run_id.clone()),
            turn_id: None,
            task_id: Some(task.id.clone()),
            agent_instance_id: None,
            aggregate: AggregateRef {
                kind: "task".into(),
                id: task.id.to_string(),
                extra: JsonObject::new(),
            },
            actor: Actor {
                kind: "system".into(),
                id: "runtime".into(),
                extra: JsonObject::new(),
            },
            correlation_id: "corr_live_reconcile".into(),
            causation_id: None,
            payload: JsonObject::new(),
            metadata: JsonObject::new(),
            previous_hash: None,
            event_hash: "fixture-hash-live".into(),
            extra: JsonObject::new(),
        };
        let mut fixture = MockFixture::minimal();
        fixture.runs.push(run.clone());
        fixture.tasks.push(task.clone());
        let api = MockPuntyApi::new(fixture);
        api.set_stream_script(
            run_id.clone(),
            vec![Ok(EventStreamMessage::Event(Box::new(event)))],
        )
        .expect("stream script");
        let store = DesktopStore::default();
        store
            .apply(StateUpdate::RunsLoaded {
                workspace_id,
                values: vec![run],
            })
            .expect("runs");
        store
            .apply_local_action(&DesktopAction::SelectRun {
                run_id: run_id.clone(),
            })
            .expect("selection");
        let mut reconnect_attempt = 0;
        let error = runtime
            .block_on(consume_stream(
                &api,
                &store,
                &run_id,
                0,
                &UiInvalidationHub::default(),
                &mut reconnect_attempt,
            ))
            .expect_err("finite mock stream reconnects after its event");
        assert!(error.to_string().contains("event stream ended"));
        let model = store.snapshot().expect("snapshot");
        assert_eq!(model.tasks.get(&task.id), Some(&task));
        assert_eq!(
            model.resource_state(ResourceClass::Tasks),
            Some(&ResourceState::Ready)
        );
    }
}
