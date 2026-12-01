//! Deterministic in-process transport used by state, widget, and screenshot tests.
//!
//! Explicitly queued responses always take precedence, including queued errors. Unscripted
//! commands use a small in-memory authority so the production desktop can be exercised without a
//! Python service. The authority models transport-visible CRUD and canonical evidence only; it
//! does not evaluate policy, invoke models, execute tools, or reproduce the Python runtime.

use std::collections::{BTreeMap, VecDeque};
use std::path::{Component, Path};
use std::sync::{Arc, Mutex, MutexGuard};

use async_trait::async_trait;
use futures::stream;
use serde::Serialize;
use serde::de::DeserializeOwned;
use serde_json::Value;

use crate::dto::*;
use crate::error::ApiError;
use crate::service::{ApprovalFilter, EventStream, EventStreamMessage, PuntyApi};

#[derive(Clone, Debug, PartialEq)]
pub struct MockCommand {
    pub operation: String,
    pub target: String,
    pub body: Value,
    pub idempotency_key: Option<String>,
}

#[derive(Clone, Debug)]
pub struct MockFixture {
    pub auth_config: AuthConfig,
    pub health: Health,
    pub capabilities: Capabilities,
    pub event_contract: EventContract,
    pub workspaces: Vec<Workspace>,
    pub runs: Vec<Run>,
    pub tasks: Vec<Task>,
    pub agents: Vec<AgentInstance>,
    pub teams: Vec<TeamInstance>,
    pub agent_definitions: Vec<AgentDefinition>,
    pub contexts: Vec<ContextManifest>,
    pub executions: Vec<ExecutionJob>,
    pub approvals: Vec<Approval>,
    pub models: Vec<ModelEntry>,
    pub model_providers: Vec<ModelProvider>,
    pub discovered_models: BTreeMap<String, Vec<DiscoveredModel>>,
    pub model_health: Vec<JsonObject>,
    pub model_leases: JsonObject,
    pub artifacts: Vec<Artifact>,
    pub artifact_states: BTreeMap<ArtifactId, ArtifactState>,
    pub schedules: Vec<Schedule>,
    pub tools: Vec<ToolManifest>,
    pub workspace_git_statuses: BTreeMap<WorkspaceId, WorkspaceGitStatus>,
    pub workspace_git_diffs: BTreeMap<(WorkspaceId, WorkspaceGitDiffQuery), WorkspaceGitDiff>,
    pub files: BTreeMap<(WorkspaceId, String), Vec<FileEntry>>,
    pub file_contents: BTreeMap<(WorkspaceId, String), FileContents>,
    pub binary_files: BTreeMap<(WorkspaceId, String), Vec<u8>>,
    pub artifact_bytes: BTreeMap<ArtifactId, Vec<u8>>,
    pub artifact_previews: BTreeMap<ArtifactId, Vec<u8>>,
    pub knowledge_bases: Vec<KnowledgeBase>,
    pub workspace_archives: BTreeMap<WorkspaceId, Vec<u8>>,
    pub events: BTreeMap<RunId, Vec<EventEnvelope>>,
    pub snapshot_page_size: usize,
}

impl MockFixture {
    pub fn minimal() -> Self {
        Self {
            auth_config: AuthConfig {
                auth_required: false,
                token_source: "disabled".to_owned(),
                token_hint: None,
                extra: JsonObject::new(),
            },
            health: Health {
                status: "ok".to_owned(),
                mode: "mock".to_owned(),
                database: "deterministic".to_owned(),
                database_backend: "mock".to_owned(),
                execution_backends: JsonObject::new(),
                event_vocabulary_size: 109,
                nats: Value::Null,
                lancedb: Value::Null,
                extra: JsonObject::new(),
            },
            capabilities: Capabilities {
                mode: "mock".to_owned(),
                runtime: "mock".to_owned(),
                features: JsonObject::new(),
                extra: JsonObject::new(),
            },
            event_contract: EventContract {
                api_version: "v1".to_owned(),
                envelope_version: 1,
                vocabulary_schema_version: 1,
                vocabulary_closed: true,
                event_kinds: Vec::new(),
                cursor: EventStreamCursorContract {
                    field: "sequence".to_owned(),
                    scope: "run".to_owned(),
                    initial_value: 0,
                    snapshot_page_size: 1_000,
                    sse_query_parameter: "after_sequence".to_owned(),
                    last_event_id_is_cursor: false,
                    extra: JsonObject::new(),
                },
                extra: JsonObject::new(),
            },
            workspaces: Vec::new(),
            runs: Vec::new(),
            tasks: Vec::new(),
            agents: Vec::new(),
            teams: Vec::new(),
            agent_definitions: Vec::new(),
            contexts: Vec::new(),
            executions: Vec::new(),
            approvals: Vec::new(),
            models: Vec::new(),
            model_providers: Vec::new(),
            discovered_models: BTreeMap::new(),
            model_health: Vec::new(),
            model_leases: JsonObject::new(),
            artifacts: Vec::new(),
            artifact_states: BTreeMap::new(),
            schedules: Vec::new(),
            tools: Vec::new(),
            workspace_git_statuses: BTreeMap::new(),
            workspace_git_diffs: BTreeMap::new(),
            files: BTreeMap::new(),
            file_contents: BTreeMap::new(),
            binary_files: BTreeMap::new(),
            artifact_bytes: BTreeMap::new(),
            artifact_previews: BTreeMap::new(),
            knowledge_bases: Vec::new(),
            workspace_archives: BTreeMap::new(),
            events: BTreeMap::new(),
            snapshot_page_size: 1_000,
        }
    }

    /// A populated, deterministic fixture suitable for directly operating the production shell.
    ///
    /// Keep [`Self::minimal`] for empty/loading-state and narrowly constructed unit tests. This
    /// seed deliberately includes every major query surface while remaining small enough to make
    /// command round trips easy to inspect.
    pub fn operable() -> Self {
        let workspace_id = WorkspaceId::new("ws_mock_primary");
        let run_id = RunId::new("run_mock_primary");
        let definition_id = AgentDefinitionId::new("agentdef_mock_root");
        let agent_id = AgentInstanceId::new("agentinst_mock_root");
        let task_id = TaskId::new("task_mock_primary");
        let approval_id = ApprovalId::new("approval_mock_network");
        let artifact_id = ArtifactId::new("artifact_mock_brief");
        let knowledge_base_id = KnowledgeBaseId::new("kb_mock_handbook");
        let schedule_id = ScheduleId::new("schedule_mock_review");
        let created_at = mock_timestamp(0);

        let workspace = Workspace {
            id: workspace_id.clone(),
            name: "Mock product workspace".to_owned(),
            root_path: "/mock/workspaces/product".to_owned(),
            state: WorkspaceState::new("active"),
            version: 1,
            created_at: created_at.clone(),
            updated_at: created_at.clone(),
            extra: JsonObject::new(),
        };
        let definition = AgentDefinition {
            id: Some(definition_id.clone()),
            schema_version: 1,
            version: Some("1".to_owned()),
            name: "root-architect".to_owned(),
            title: "Root Architect".to_owned(),
            description: "Deterministic operator-facing mock agent".to_owned(),
            source: "mock".to_owned(),
            status: "active".to_owned(),
            instructions: AgentInstructions {
                system: "Coordinate the deterministic mock workspace.".to_owned(),
                task_template: None,
                modules: Vec::new(),
                examples: Vec::new(),
                extra: JsonObject::new(),
            },
            model_policy: AgentModelPolicy {
                profile: "logical/reasoning-large".to_owned(),
                model_selection: Some("mock:deterministic".to_owned()),
                extra: JsonObject::new(),
            },
            capabilities: AgentCapabilities {
                tools: vec!["workspace.read".to_owned(), "workspace.write".to_owned()],
                maximum_side_effect: "workspace_write".to_owned(),
                connection_ids: Vec::new(),
                mcp_servers: Vec::new(),
                api_scopes: Vec::new(),
                extra: JsonObject::new(),
            },
            extra: JsonObject::new(),
        };
        let run = Run {
            id: run_id.clone(),
            workspace_id: workspace_id.clone(),
            title: "Build the complete operator experience".to_owned(),
            state: RunState::new("running"),
            root_agent: definition.name.clone(),
            root_agent_definition_id: Some(definition_id.clone()),
            model_profile: "logical/reasoning-large".to_owned(),
            model_selection: Some("mock:deterministic".to_owned()),
            budget_usd: 25.0,
            spent_usd: 1.25,
            version: 1,
            created_at: created_at.clone(),
            updated_at: mock_timestamp(1),
            extra: JsonObject::new(),
        };
        let agent = AgentInstance {
            id: agent_id.clone(),
            run_id: run_id.clone(),
            definition_id: definition_id.clone(),
            name: definition.name.clone(),
            title: definition.title.clone(),
            state: AgentState::new("running"),
            parent_agent_instance_id: None,
            model_profile: run.model_profile.clone(),
            workspace_path: Some(workspace.root_path.clone()),
            version: 1,
            created_at: mock_timestamp(1),
            updated_at: mock_timestamp(2),
            extra: JsonObject::new(),
        };
        let task = Task {
            id: task_id.clone(),
            run_id: run_id.clone(),
            title: "Inspect the native workbench".to_owned(),
            description: "Exercise every visible surface and preserve evidence.".to_owned(),
            state: TaskState::new("running"),
            assignee_agent_instance_id: Some(agent_id.clone()),
            ordinal: 1,
            version: 1,
            created_at: mock_timestamp(2),
            updated_at: mock_timestamp(3),
            extra: JsonObject::new(),
        };
        let approval = Approval {
            id: approval_id.clone(),
            workspace_id: workspace_id.clone(),
            run_id: run_id.clone(),
            state: ApprovalState::new("pending"),
            kind: "tool.network".to_owned(),
            title: "Allow documentation lookup".to_owned(),
            summary: "The mock agent requests one outbound documentation read.".to_owned(),
            details: BTreeMap::from([
                (
                    "resource".to_owned(),
                    Value::String("docs.example.test".to_owned()),
                ),
                ("scope".to_owned(), Value::String("once".to_owned())),
            ]),
            created_at: mock_timestamp(4),
            decided_at: None,
            decision_comment: None,
            extra: JsonObject::new(),
        };
        let artifact_content =
            "# Mock review brief\n\nThis artifact is safe, deterministic evidence.";
        let artifact = Artifact {
            id: artifact_id.clone(),
            workspace_id: workspace_id.clone(),
            run_id: Some(run_id.clone()),
            name: "review-brief.md".to_owned(),
            media_type: "text/markdown".to_owned(),
            sha256: mock_digest(artifact_content.as_bytes()),
            size_bytes: artifact_content.len() as u64,
            metadata: BTreeMap::from([(
                "producer".to_owned(),
                Value::String("mock-authority".to_owned()),
            )]),
            created_at: mock_timestamp(5),
            extra: JsonObject::new(),
        };
        let knowledge_base = KnowledgeBase {
            id: knowledge_base_id,
            workspace_id: workspace_id.clone(),
            name: "Product handbook".to_owned(),
            kind: "documents".to_owned(),
            source: "workspace://docs".to_owned(),
            status: "ready".to_owned(),
            attached: true,
            permissions: vec!["read".to_owned()],
            retrieval: BTreeMap::from([("top_k".to_owned(), Value::from(8))]),
            memory_write_mode: "candidate".to_owned(),
            size_bytes: 65_536,
            created_at: mock_timestamp(1),
            updated_at: mock_timestamp(5),
            extra: JsonObject::new(),
        };
        let schedule = Schedule {
            id: schedule_id,
            workspace_id: workspace_id.clone(),
            title: "Daily readiness review".to_owned(),
            prompt: "Review open work and summarize release risk.".to_owned(),
            mode: InteractionMode::Review,
            agent_definition_id: definition_id,
            model_profile: run.model_profile.clone(),
            model_selection: run.model_selection.clone(),
            budget_usd: 2.0,
            enabled: true,
            status: ScheduleStatus::new("active"),
            schedule: ScheduleTiming::Daily {
                local_time: "09:00".to_owned(),
                timezone: "America/New_York".to_owned(),
            },
            next_run_at: Some("2026-08-11T13:00:00Z".to_owned()),
            last_run_at: None,
            last_run_id: None,
            last_error: None,
            version: 1,
            created_at: mock_timestamp(1),
            updated_at: mock_timestamp(1),
            archived_at: None,
            extra: JsonObject::new(),
        };
        let model = ModelEntry {
            provider: "mock".to_owned(),
            model: "deterministic".to_owned(),
            profiles: vec!["logical/reasoning-large".to_owned()],
            capabilities: vec![
                "text".to_owned(),
                "tools".to_owned(),
                "reasoning".to_owned(),
            ],
            context_tokens: 131_072,
            local: true,
            enabled: true,
            healthy: true,
            priority: 100,
            cost_input_per_million: 0.0,
            cost_output_per_million: 0.0,
            metadata: BTreeMap::from([(
                "reasoning_efforts".to_owned(),
                serde_json::json!(["none", "enabled", "low", "high"]),
            )]),
            extra: JsonObject::new(),
        };
        let readme = "# Mock workspace\n\nEdit this file through the deterministic API.";
        let file_entries = vec![
            FileEntry {
                path: "README.md".to_owned(),
                kind: "file".to_owned(),
                size_bytes: readme.len() as u64,
                modified_ns: 1,
                extra: JsonObject::new(),
            },
            FileEntry {
                path: "src".to_owned(),
                kind: "directory".to_owned(),
                size_bytes: 0,
                modified_ns: 1,
                extra: JsonObject::new(),
            },
        ];

        let mut fixture = Self::minimal();
        fixture.capabilities.features = BTreeMap::from([
            ("canonical_events".to_owned(), Value::Bool(true)),
            ("scheduler".to_owned(), Value::Bool(true)),
            ("named_knowledge_bases".to_owned(), Value::Bool(true)),
            ("artifact_state".to_owned(), Value::Bool(true)),
            ("git".to_owned(), Value::Bool(true)),
            ("registered_tool_count".to_owned(), Value::from(2)),
        ]);
        fixture.workspaces.push(workspace.clone());
        fixture.runs.push(run.clone());
        fixture.tasks.push(task.clone());
        fixture.agents.push(agent.clone());
        fixture.teams.push(TeamInstance {
            id: TeamInstanceId::new("teaminst_mock_primary"),
            run_id: run_id.clone(),
            topology: "hierarchical".to_owned(),
            state: TeamState::new("running"),
            root_agent_instance_id: Some(agent_id.clone()),
            member_ids: vec![agent_id.clone()],
            definition: JsonObject::new(),
            created_at: mock_timestamp(1),
            updated_at: mock_timestamp(2),
            extra: JsonObject::new(),
        });
        fixture.agent_definitions.push(definition);
        fixture.contexts.push(ContextManifest {
            schema_version: 1,
            context_id: ContextId::new("ctx_mock_primary"),
            workspace_id: workspace_id.clone(),
            run_id: run_id.clone(),
            agent_instance_id: agent_id.clone(),
            model_profile: run.model_profile.clone(),
            max_input_tokens: 100_000,
            reserved_output_tokens: 8_192,
            total_estimated_tokens: 12_400,
            sources: Vec::new(),
            omitted_sources: Vec::new(),
            created_at: mock_timestamp(3),
            metadata: JsonObject::new(),
            extra: JsonObject::new(),
        });
        fixture.executions.push(ExecutionJob {
            id: ExecutionId::new("exec_mock_tests"),
            workspace_id: workspace_id.clone(),
            run_id: run_id.clone(),
            agent_instance_id: Some(agent_id.clone()),
            tool_call_id: Some("toolcall_mock_tests".to_owned()),
            tool_name: "test.run".to_owned(),
            backend: "mock".to_owned(),
            state: ExecutionState::new("completed"),
            envelope: JsonObject::new(),
            result: Some(BTreeMap::from([
                (
                    "stdout".to_owned(),
                    Value::String("22 tests passed".to_owned()),
                ),
                ("stderr".to_owned(), Value::String(String::new())),
                ("exit_code".to_owned(), Value::from(0)),
            ])),
            created_at: mock_timestamp(3),
            started_at: Some(mock_timestamp(3)),
            completed_at: Some(mock_timestamp(4)),
            extra: JsonObject::new(),
        });
        fixture.approvals.push(approval.clone());
        fixture.models.push(model.clone());
        fixture.model_providers.push(ModelProvider {
            id: "mock".to_owned(),
            title: "Deterministic Mock".to_owned(),
            credential_env: String::new(),
            credential_configured: true,
            adapter_registered: true,
            local: true,
            description: "In-process deterministic response adapter".to_owned(),
            model_count: 1,
            optional_dependency: None,
            extra: JsonObject::new(),
        });
        fixture.discovered_models.insert(
            "mock".to_owned(),
            vec![DiscoveredModel {
                id: model.model.clone(),
                name: "Deterministic".to_owned(),
                context_length: model.context_tokens,
                description: "Stable mock model".to_owned(),
                capabilities: model.capabilities.clone(),
                local: true,
                input_price: Some(0.0),
                output_price: Some(0.0),
                metadata: model.metadata.clone(),
                extra: JsonObject::new(),
            }],
        );
        fixture.model_health.push(BTreeMap::from([
            ("provider".to_owned(), Value::String("mock".to_owned())),
            (
                "model".to_owned(),
                Value::String("deterministic".to_owned()),
            ),
            ("healthy".to_owned(), Value::Bool(true)),
        ]));
        fixture.model_leases = BTreeMap::from([
            ("active".to_owned(), Value::from(0)),
            ("capacity".to_owned(), Value::from(1)),
        ]);
        fixture.artifacts.push(artifact.clone());
        fixture.artifact_states.insert(
            artifact_id.clone(),
            ArtifactState {
                artifact_id: artifact_id.clone(),
                revision: 0,
                committed_revision: 0,
                values: JsonObject::new(),
                draft_values: JsonObject::new(),
                committed_values: JsonObject::new(),
                dirty: false,
                interactions: Vec::new(),
                updated_at: None,
                commit_event_id: None,
                extra: JsonObject::new(),
            },
        );
        fixture
            .artifact_bytes
            .insert(artifact_id.clone(), artifact_content.as_bytes().to_vec());
        fixture
            .artifact_previews
            .insert(artifact_id, artifact_content.as_bytes().to_vec());
        fixture.schedules.push(schedule);
        fixture.tools.extend([
            ToolManifest {
                name: "workspace.read".to_owned(),
                version: "1".to_owned(),
                title: "Read workspace file".to_owned(),
                description: "Read a bounded file from the selected workspace.".to_owned(),
                source: "native".to_owned(),
                side_effect: "read_only".to_owned(),
                execution_backend: "native".to_owned(),
                timeout_seconds: 30,
                enabled: true,
                trust: "trusted".to_owned(),
                input_schema: JsonObject::new(),
                output_schema: JsonObject::new(),
                extra: JsonObject::new(),
            },
            ToolManifest {
                name: "workspace.write".to_owned(),
                version: "1".to_owned(),
                title: "Write workspace file".to_owned(),
                description: "Atomically update a bounded workspace file.".to_owned(),
                source: "native".to_owned(),
                side_effect: "workspace_write".to_owned(),
                execution_backend: "native".to_owned(),
                timeout_seconds: 30,
                enabled: true,
                trust: "trusted".to_owned(),
                input_schema: JsonObject::new(),
                output_schema: JsonObject::new(),
                extra: JsonObject::new(),
            },
        ]);
        fixture.knowledge_bases.push(knowledge_base);
        fixture
            .files
            .insert((workspace_id.clone(), String::new()), file_entries.clone());
        fixture.file_contents.insert(
            (workspace_id.clone(), "README.md".to_owned()),
            FileContents {
                path: "README.md".to_owned(),
                content: readme.to_owned(),
                extra: JsonObject::new(),
            },
        );
        fixture.binary_files.insert(
            (workspace_id.clone(), "README.md".to_owned()),
            readme.as_bytes().to_vec(),
        );
        let git_status = WorkspaceGitStatus {
            workspace_id: workspace_id.clone(),
            workspace_state: workspace.state.clone(),
            repository: true,
            clean: false,
            branch: Some(GitBranch {
                head: Some("integration".to_owned()),
                oid: Some("mock0001".to_owned()),
                upstream: Some("origin/integration".to_owned()),
                ahead: 1,
                behind: 0,
                detached: false,
                unborn: false,
                extra: JsonObject::new(),
            }),
            entries: vec![GitStatusEntry {
                path: "README.md".to_owned(),
                original_path: None,
                kind: GitStatusKind::new("ordinary"),
                index_status: ".".to_owned(),
                worktree_status: "M".to_owned(),
                submodule: Some("N...".to_owned()),
                rename_score: None,
                extra: JsonObject::new(),
            }],
            truncated: false,
            extra: JsonObject::new(),
        };
        fixture
            .workspace_git_statuses
            .insert(workspace_id.clone(), git_status);
        let default_diff = WorkspaceGitDiffQuery::default();
        fixture.workspace_git_diffs.insert(
            (workspace_id.clone(), default_diff.clone()),
            WorkspaceGitDiff {
                workspace_id: workspace_id.clone(),
                workspace_state: workspace.state,
                repository: true,
                diff: "@@ -1 +1 @@\n-# Workspace\n+# Mock workspace\n".to_owned(),
                staged: default_diff.staged,
                path: default_diff.path,
                context_lines: default_diff.context_lines,
                truncated: false,
                output_bytes: 45,
                extra: JsonObject::new(),
            },
        );
        fixture
            .workspace_archives
            .insert(workspace_id.clone(), b"mock workspace archive\n".to_vec());
        fixture.events.insert(
            run_id.clone(),
            vec![
                fixture_event(
                    1,
                    &workspace_id,
                    &run_id,
                    "run.created",
                    "run",
                    run.id.as_str(),
                    object(&run),
                    None,
                    None,
                ),
                fixture_event(
                    2,
                    &workspace_id,
                    &run_id,
                    "agent.instance_created",
                    "agent_instance",
                    agent.id.as_str(),
                    object(&agent),
                    None,
                    Some(agent_id.clone()),
                ),
                fixture_event(
                    3,
                    &workspace_id,
                    &run_id,
                    "task.created",
                    "task",
                    task.id.as_str(),
                    object(&task),
                    Some(task_id),
                    Some(agent_id.clone()),
                ),
                fixture_event(
                    4,
                    &workspace_id,
                    &run_id,
                    "turn.started",
                    "run",
                    run.id.as_str(),
                    BTreeMap::from([(
                        "content".to_owned(),
                        Value::String(
                            "Build a complete, reviewable desktop experience.".to_owned(),
                        ),
                    )]),
                    None,
                    Some(agent_id.clone()),
                ),
                fixture_event(
                    5,
                    &workspace_id,
                    &run_id,
                    "agent.message_sent",
                    "agent_instance",
                    agent.id.as_str(),
                    BTreeMap::from([(
                        "content".to_owned(),
                        Value::String(
                            "The deterministic mock is ready for direct interaction.".to_owned(),
                        ),
                    )]),
                    None,
                    Some(agent_id.clone()),
                ),
                fixture_event(
                    6,
                    &workspace_id,
                    &run_id,
                    "approval.requested",
                    "approval",
                    approval.id.as_str(),
                    object(&approval),
                    None,
                    Some(agent_id.clone()),
                ),
                fixture_event(
                    7,
                    &workspace_id,
                    &run_id,
                    "artifact.created",
                    "artifact",
                    artifact.id.as_str(),
                    object(&artifact),
                    None,
                    Some(agent_id),
                ),
            ],
        );
        fixture
    }
}

impl Default for MockFixture {
    fn default() -> Self {
        Self::operable()
    }
}

struct MockState {
    fixture: MockFixture,
    commands: Vec<MockCommand>,
    responses: BTreeMap<String, VecDeque<Result<Value, ApiError>>>,
    stream_scripts: BTreeMap<RunId, VecDeque<Result<EventStreamMessage, ApiError>>>,
    next_serial: u64,
    clock_seconds: u64,
    message_receipts: BTreeMap<(RunId, String), (Value, CommandReceipt)>,
    run_idempotency: BTreeMap<(WorkspaceId, String), (Value, Run)>,
}

#[derive(Clone)]
pub struct MockPuntyApi {
    state: Arc<Mutex<MockState>>,
}

impl std::fmt::Debug for MockPuntyApi {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("MockPuntyApi")
            .finish_non_exhaustive()
    }
}

impl MockPuntyApi {
    pub fn new(fixture: MockFixture) -> Self {
        Self {
            state: Arc::new(Mutex::new(MockState {
                fixture,
                commands: Vec::new(),
                responses: BTreeMap::new(),
                stream_scripts: BTreeMap::new(),
                next_serial: 1,
                clock_seconds: 60,
                message_receipts: BTreeMap::new(),
                run_idempotency: BTreeMap::new(),
            })),
        }
    }

    fn state(&self) -> Result<MutexGuard<'_, MockState>, ApiError> {
        self.state
            .lock()
            .map_err(|_| ApiError::Protocol("mock transport lock was poisoned".to_owned()))
    }

    pub fn push_response<T: Serialize>(
        &self,
        operation: &str,
        response: Result<&T, ApiError>,
    ) -> Result<(), ApiError> {
        let response = response
            .map(|value| {
                serde_json::to_value(value).map_err(|error| ApiError::Decode {
                    context: format!("mock {operation} response"),
                    detail: error.to_string(),
                })
            })
            .and_then(|value| value);
        self.state()?
            .responses
            .entry(operation.to_owned())
            .or_default()
            .push_back(response);
        Ok(())
    }

    pub fn set_stream_script(
        &self,
        run_id: RunId,
        messages: Vec<Result<EventStreamMessage, ApiError>>,
    ) -> Result<(), ApiError> {
        self.state()?.stream_scripts.insert(run_id, messages.into());
        Ok(())
    }

    pub fn commands(&self) -> Result<Vec<MockCommand>, ApiError> {
        Ok(self.state()?.commands.clone())
    }

    fn query<T>(&self, select: impl FnOnce(&MockFixture) -> T) -> Result<T, ApiError> {
        Ok(select(&self.state()?.fixture))
    }

    fn record<B: Serialize>(
        &self,
        operation: &str,
        target: impl Into<String>,
        body: &B,
        idempotency_key: Option<&str>,
    ) -> Result<(), ApiError> {
        let body = serde_json::to_value(body).map_err(|error| ApiError::Decode {
            context: format!("mock {operation} command"),
            detail: error.to_string(),
        })?;
        self.state()?.commands.push(MockCommand {
            operation: operation.to_owned(),
            target: target.into(),
            body,
            idempotency_key: idempotency_key.map(str::to_owned),
        });
        Ok(())
    }

    fn take_scripted<T: DeserializeOwned>(&self, operation: &str) -> Result<Option<T>, ApiError> {
        let Some(response) = self
            .state()?
            .responses
            .get_mut(operation)
            .and_then(VecDeque::pop_front)
        else {
            return Ok(None);
        };
        let response = response?;
        serde_json::from_value(response)
            .map(Some)
            .map_err(|error| ApiError::Decode {
                context: format!("mock {operation} response"),
                detail: error.to_string(),
            })
    }
}

impl Default for MockPuntyApi {
    fn default() -> Self {
        Self::new(MockFixture::default())
    }
}

impl MockState {
    fn next_id(&mut self, prefix: &str) -> String {
        let value = format!("{prefix}_{:026}", self.next_serial);
        self.next_serial += 1;
        value
    }

    fn tick(&mut self) -> String {
        let value = mock_timestamp(self.clock_seconds);
        self.clock_seconds += 1;
        value
    }

    #[allow(clippy::too_many_arguments)]
    fn append_event(
        &mut self,
        workspace_id: &WorkspaceId,
        run_id: &RunId,
        kind: &str,
        aggregate_kind: &str,
        aggregate_id: &str,
        payload: JsonObject,
        task_id: Option<TaskId>,
        agent_instance_id: Option<AgentInstanceId>,
    ) -> EventEnvelope {
        let sequence = self
            .fixture
            .events
            .get(run_id)
            .and_then(|events| events.last())
            .map_or(1, |event| event.sequence + 1);
        let global_sequence = self
            .fixture
            .events
            .values()
            .flat_map(|events| events.iter())
            .map(|event| event.global_sequence)
            .max()
            .unwrap_or(0)
            + 1;
        let previous_hash = self
            .fixture
            .events
            .get(run_id)
            .and_then(|events| events.last())
            .map(|event| event.event_hash.clone());
        let event = EventEnvelope {
            event_id: EventId::new(self.next_id("evt")),
            event_kind: EventKind::new(kind),
            event_version: 1,
            sequence,
            global_sequence,
            occurred_at: self.tick(),
            workspace_id: workspace_id.clone(),
            run_id: Some(run_id.clone()),
            turn_id: None,
            task_id,
            agent_instance_id,
            aggregate: AggregateRef {
                kind: aggregate_kind.to_owned(),
                id: aggregate_id.to_owned(),
                extra: JsonObject::new(),
            },
            actor: Actor {
                kind: "system".to_owned(),
                id: "mock-authority".to_owned(),
                extra: JsonObject::new(),
            },
            correlation_id: format!("mock-{global_sequence}"),
            causation_id: None,
            payload,
            metadata: BTreeMap::from([("mock".to_owned(), Value::Bool(true))]),
            previous_hash,
            event_hash: format!("mock-hash-{global_sequence:026}"),
            extra: JsonObject::new(),
        };
        self.fixture
            .events
            .entry(run_id.clone())
            .or_default()
            .push(event.clone());
        event
    }
}

fn mock_timestamp(seconds: u64) -> String {
    let seconds = seconds % 86_400;
    format!(
        "2026-08-10T{:02}:{:02}:{:02}Z",
        seconds / 3_600,
        (seconds % 3_600) / 60,
        seconds % 60
    )
}

fn mock_digest(bytes: &[u8]) -> String {
    let hash = bytes.iter().fold(0xcbf29ce484222325_u64, |hash, byte| {
        (hash ^ u64::from(*byte)).wrapping_mul(0x100000001b3)
    });
    format!("{hash:016x}").repeat(4)
}

fn object<T: Serialize>(value: &T) -> JsonObject {
    serde_json::to_value(value)
        .ok()
        .and_then(|value| serde_json::from_value(value).ok())
        .unwrap_or_default()
}

#[allow(clippy::too_many_arguments)]
fn fixture_event(
    sequence: u64,
    workspace_id: &WorkspaceId,
    run_id: &RunId,
    kind: &str,
    aggregate_kind: &str,
    aggregate_id: &str,
    payload: JsonObject,
    task_id: Option<TaskId>,
    agent_instance_id: Option<AgentInstanceId>,
) -> EventEnvelope {
    EventEnvelope {
        event_id: EventId::new(format!("evt_mock_{sequence:020}")),
        event_kind: EventKind::new(kind),
        event_version: 1,
        sequence,
        global_sequence: sequence,
        occurred_at: mock_timestamp(sequence),
        workspace_id: workspace_id.clone(),
        run_id: Some(run_id.clone()),
        turn_id: None,
        task_id,
        agent_instance_id,
        aggregate: AggregateRef {
            kind: aggregate_kind.to_owned(),
            id: aggregate_id.to_owned(),
            extra: JsonObject::new(),
        },
        actor: Actor {
            kind: "system".to_owned(),
            id: "mock-authority".to_owned(),
            extra: JsonObject::new(),
        },
        correlation_id: format!("mock-{sequence}"),
        causation_id: None,
        payload,
        metadata: BTreeMap::from([("mock".to_owned(), Value::Bool(true))]),
        previous_hash: (sequence > 1).then(|| format!("mock-hash-{:026}", sequence - 1)),
        event_hash: format!("mock-hash-{sequence:026}"),
        extra: JsonObject::new(),
    }
}

fn upsert_workspace(items: &mut Vec<Workspace>, value: Workspace) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_run(items: &mut Vec<Run>, value: Run) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_task(items: &mut Vec<Task>, value: Task) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_definition(items: &mut Vec<AgentDefinition>, value: AgentDefinition) {
    let existing = items.iter_mut().find(|item| match value.id.as_ref() {
        Some(id) => item.id.as_ref() == Some(id),
        None => item.id.is_none() && item.name == value.name,
    });
    if let Some(item) = existing {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_approval(items: &mut Vec<Approval>, value: Approval) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_model(items: &mut Vec<ModelEntry>, value: ModelEntry) {
    if let Some(item) = items
        .iter_mut()
        .find(|item| item.provider == value.provider && item.model == value.model)
    {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_artifact(items: &mut Vec<Artifact>, value: Artifact) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_knowledge_base(items: &mut Vec<KnowledgeBase>, value: KnowledgeBase) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_schedule(items: &mut Vec<Schedule>, value: Schedule) {
    if let Some(item) = items.iter_mut().find(|item| item.id == value.id) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn upsert_tool(items: &mut Vec<ToolManifest>, value: ToolManifest) {
    if let Some(item) = items.iter_mut().find(|item| item.name == value.name) {
        *item = value;
    } else {
        items.push(value);
    }
}

fn increment_string_version(version: Option<&str>) -> String {
    version
        .and_then(|value| value.parse::<u64>().ok())
        .unwrap_or(0)
        .saturating_add(1)
        .to_string()
}

fn task_event_kind(state: &str) -> &'static str {
    match state {
        "assigned" => "task.assigned",
        "running" => "task.started",
        "blocked" => "task.blocked",
        "completed" => "task.completed",
        "failed" => "task.failed",
        "cancelled" => "task.cancelled",
        _ => "task.queued",
    }
}

fn empty_git_status(workspace: &Workspace) -> WorkspaceGitStatus {
    WorkspaceGitStatus {
        workspace_id: workspace.id.clone(),
        workspace_state: workspace.state.clone(),
        repository: false,
        clean: true,
        branch: None,
        entries: Vec::new(),
        truncated: false,
        extra: JsonObject::new(),
    }
}

fn empty_git_diff(workspace: &Workspace, query: &WorkspaceGitDiffQuery) -> WorkspaceGitDiff {
    WorkspaceGitDiff {
        workspace_id: workspace.id.clone(),
        workspace_state: workspace.state.clone(),
        repository: false,
        diff: String::new(),
        staged: query.staged,
        path: query.path.clone(),
        context_lines: query.context_lines,
        truncated: false,
        output_bytes: 0,
        extra: JsonObject::new(),
    }
}

fn empty_artifact_state(artifact_id: &ArtifactId) -> ArtifactState {
    ArtifactState {
        artifact_id: artifact_id.clone(),
        revision: 0,
        committed_revision: 0,
        values: JsonObject::new(),
        draft_values: JsonObject::new(),
        committed_values: JsonObject::new(),
        dirty: false,
        interactions: Vec::new(),
        updated_at: None,
        commit_event_id: None,
        extra: JsonObject::new(),
    }
}

fn append_mock_turn(
    state: &mut MockState,
    run: &Run,
    content: &str,
    addressed_agent_id: Option<AgentInstanceId>,
) {
    let agent_id = addressed_agent_id
        .filter(|candidate| {
            state
                .fixture
                .agents
                .iter()
                .any(|agent| agent.run_id == run.id && &agent.id == candidate)
        })
        .or_else(|| {
            state
                .fixture
                .agents
                .iter()
                .find(|agent| agent.run_id == run.id)
                .map(|agent| agent.id.clone())
        });
    let aggregate_id = agent_id
        .as_ref()
        .map_or_else(|| run.id.as_str(), AgentInstanceId::as_str)
        .to_owned();
    state.append_event(
        &run.workspace_id,
        &run.id,
        "turn.started",
        "run",
        run.id.as_str(),
        BTreeMap::from([
            ("content".to_owned(), Value::String(content.to_owned())),
            ("mode".to_owned(), Value::String("discuss".to_owned())),
        ]),
        None,
        agent_id.clone(),
    );
    state.append_event(
        &run.workspace_id,
        &run.id,
        "model.request_started",
        "run",
        run.id.as_str(),
        BTreeMap::from([(
            "model_profile".to_owned(),
            Value::String(run.model_profile.clone()),
        )]),
        None,
        agent_id.clone(),
    );
    state.append_event(
        &run.workspace_id,
        &run.id,
        "agent.message_sent",
        if agent_id.is_some() {
            "agent_instance"
        } else {
            "run"
        },
        &aggregate_id,
        BTreeMap::from([(
            "content".to_owned(),
            Value::String(format!("Mock agent acknowledged: {}", content.trim())),
        )]),
        None,
        agent_id.clone(),
    );
    state.append_event(
        &run.workspace_id,
        &run.id,
        "turn.completed",
        "run",
        run.id.as_str(),
        BTreeMap::from([("status".to_owned(), Value::String("completed".to_owned()))]),
        None,
        agent_id,
    );
    let timestamp = state.tick();
    if let Some(stored) = state.fixture.runs.iter_mut().find(|item| item.id == run.id) {
        stored.updated_at = timestamp;
        stored.version += 1;
    }
}

fn next_schedule_time(timing: &ScheduleTiming) -> String {
    match timing {
        ScheduleTiming::Once { run_at } => run_at.clone(),
        ScheduleTiming::Interval { start_at, .. } => start_at
            .clone()
            .unwrap_or_else(|| "2026-08-10T00:01:00Z".to_owned()),
        ScheduleTiming::Daily { local_time, .. } => {
            format!("2026-08-11T{local_time}:00Z")
        }
    }
}

fn validate_mock_path(path: &str) -> Result<(), ApiError> {
    if path.is_empty() || path.contains('\\') {
        return Err(ApiError::Protocol(
            "mock file path must be a non-empty relative POSIX path".to_owned(),
        ));
    }
    let path = Path::new(path);
    if path.is_absolute()
        || path
            .components()
            .any(|component| !matches!(component, Component::Normal(_)))
    {
        return Err(ApiError::Protocol(
            "mock file path must remain inside the workspace".to_owned(),
        ));
    }
    Ok(())
}

fn join_mock_path(target_dir: &str, filename: &str) -> Result<String, ApiError> {
    validate_mock_path(filename)?;
    if filename.contains('/') {
        return Err(ApiError::Protocol(
            "mock upload filename must not contain a directory".to_owned(),
        ));
    }
    if target_dir.is_empty() {
        return Ok(filename.to_owned());
    }
    validate_mock_path(target_dir)?;
    Ok(format!("{target_dir}/{filename}"))
}

fn require_active_workspace(
    fixture: &MockFixture,
    workspace_id: &WorkspaceId,
) -> Result<(), ApiError> {
    let workspace = fixture
        .workspaces
        .iter()
        .find(|workspace| &workspace.id == workspace_id)
        .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
    if workspace.state.as_str() != "active" {
        return Err(ApiError::Protocol(
            "mock cannot mutate files in an archived workspace".to_owned(),
        ));
    }
    Ok(())
}

fn install_file_entry(
    fixture: &mut MockFixture,
    workspace_id: &WorkspaceId,
    entry: FileEntry,
    bytes: Option<Vec<u8>>,
) {
    let root = fixture
        .files
        .entry((workspace_id.clone(), String::new()))
        .or_default();
    root.retain(|item| item.path != entry.path);
    root.push(entry.clone());
    root.sort_by(|left, right| left.path.cmp(&right.path));

    if let Some((parent, _)) = entry.path.rsplit_once('/') {
        let listing = fixture
            .files
            .entry((workspace_id.clone(), parent.to_owned()))
            .or_default();
        listing.retain(|item| item.path != entry.path);
        listing.push(entry.clone());
        listing.sort_by(|left, right| left.path.cmp(&right.path));
    }
    if let Some(bytes) = bytes {
        fixture
            .binary_files
            .insert((workspace_id.clone(), entry.path), bytes);
    }
}

fn remove_file(fixture: &mut MockFixture, workspace_id: &WorkspaceId, path: &str) -> bool {
    let prefix = format!("{path}/");
    let before = fixture.binary_files.len() + fixture.file_contents.len();
    fixture.binary_files.retain(|(id, candidate), _| {
        id != workspace_id || (candidate != path && !candidate.starts_with(&prefix))
    });
    fixture.file_contents.retain(|(id, candidate), _| {
        id != workspace_id || (candidate != path && !candidate.starts_with(&prefix))
    });
    let mut listed = false;
    for ((id, _), entries) in &mut fixture.files {
        if id == workspace_id {
            let entry_count = entries.len();
            entries.retain(|entry| entry.path != path && !entry.path.starts_with(&prefix));
            listed |= entry_count != entries.len();
        }
    }
    before != fixture.binary_files.len() + fixture.file_contents.len() || listed
}

fn not_found(kind: &str, id: &str) -> ApiError {
    ApiError::Protocol(format!("mock fixture has no {kind} {id}"))
}

#[async_trait]
impl PuntyApi for MockPuntyApi {
    async fn auth_config(&self) -> Result<AuthConfig, ApiError> {
        self.query(|fixture| fixture.auth_config.clone())
    }

    async fn health(&self) -> Result<Health, ApiError> {
        self.query(|fixture| fixture.health.clone())
    }

    async fn capabilities(&self) -> Result<Capabilities, ApiError> {
        self.query(|fixture| fixture.capabilities.clone())
    }

    async fn event_contract(&self) -> Result<EventContract, ApiError> {
        self.query(|fixture| fixture.event_contract.clone())
    }

    async fn list_workspaces(&self) -> Result<Vec<Workspace>, ApiError> {
        self.query(|fixture| fixture.workspaces.clone())
    }

    async fn create_workspace(&self, request: &CreateWorkspace) -> Result<Workspace, ApiError> {
        self.record("create_workspace", "workspaces", request, None)?;
        if let Some(workspace) = self.take_scripted::<Workspace>("create_workspace")? {
            let mut state = self.state()?;
            upsert_workspace(&mut state.fixture.workspaces, workspace.clone());
            state
                .fixture
                .files
                .entry((workspace.id.clone(), String::new()))
                .or_default();
            state
                .fixture
                .workspace_git_statuses
                .entry(workspace.id.clone())
                .or_insert_with(|| empty_git_status(&workspace));
            let query = WorkspaceGitDiffQuery::default();
            state
                .fixture
                .workspace_git_diffs
                .entry((workspace.id.clone(), query.clone()))
                .or_insert_with(|| empty_git_diff(&workspace, &query));
            state
                .fixture
                .workspace_archives
                .entry(workspace.id.clone())
                .or_insert_with(|| format!("mock archive for {}\n", workspace.name).into_bytes());
            return Ok(workspace);
        }
        if request.name.trim().is_empty() {
            return Err(ApiError::Protocol(
                "mock workspace name cannot be empty".to_owned(),
            ));
        }
        let mut state = self.state()?;
        let id = WorkspaceId::new(state.next_id("ws"));
        let timestamp = state.tick();
        let workspace = Workspace {
            id: id.clone(),
            name: request.name.trim().to_owned(),
            root_path: request
                .root_path
                .clone()
                .unwrap_or_else(|| format!("/mock/workspaces/{}", id.as_str())),
            state: WorkspaceState::new("active"),
            version: 1,
            created_at: timestamp.clone(),
            updated_at: timestamp,
            extra: JsonObject::new(),
        };
        state.fixture.workspaces.push(workspace.clone());
        state
            .fixture
            .files
            .insert((id.clone(), String::new()), Vec::new());
        state
            .fixture
            .workspace_git_statuses
            .insert(id.clone(), empty_git_status(&workspace));
        let query = WorkspaceGitDiffQuery::default();
        state.fixture.workspace_git_diffs.insert(
            (id.clone(), query.clone()),
            empty_git_diff(&workspace, &query),
        );
        state.fixture.workspace_archives.insert(
            id,
            format!("mock archive for {}\n", workspace.name).into_bytes(),
        );
        Ok(workspace)
    }

    async fn update_workspace(
        &self,
        workspace_id: &WorkspaceId,
        request: &UpdateWorkspace,
    ) -> Result<Workspace, ApiError> {
        self.record("update_workspace", workspace_id.to_string(), request, None)?;
        if let Some(workspace) = self.take_scripted::<Workspace>("update_workspace")? {
            upsert_workspace(&mut self.state()?.fixture.workspaces, workspace.clone());
            return Ok(workspace);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let workspace = state
            .fixture
            .workspaces
            .iter_mut()
            .find(|workspace| &workspace.id == workspace_id)
            .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
        if let Some(name) = request.name.as_deref() {
            if name.trim().is_empty() {
                return Err(ApiError::Protocol(
                    "mock workspace name cannot be empty".to_owned(),
                ));
            }
            workspace.name = name.trim().to_owned();
        }
        if let Some(value) = request.state.as_ref() {
            workspace.state = value.clone();
        }
        workspace.version += 1;
        workspace.updated_at = timestamp;
        let workspace = workspace.clone();
        if let Some(status) = state.fixture.workspace_git_statuses.get_mut(workspace_id) {
            status.workspace_state = workspace.state.clone();
        }
        for ((id, _), diff) in &mut state.fixture.workspace_git_diffs {
            if id == workspace_id {
                diff.workspace_state = workspace.state.clone();
            }
        }
        Ok(workspace)
    }

    async fn workspace_git_status(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<WorkspaceGitStatus, ApiError> {
        let mut state = self.state()?;
        if let Some(status) = state
            .fixture
            .workspace_git_statuses
            .get(workspace_id)
            .cloned()
        {
            return Ok(status);
        }
        let workspace = state
            .fixture
            .workspaces
            .iter()
            .find(|workspace| &workspace.id == workspace_id)
            .cloned()
            .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
        let status = empty_git_status(&workspace);
        state
            .fixture
            .workspace_git_statuses
            .insert(workspace_id.clone(), status.clone());
        Ok(status)
    }

    async fn workspace_git_diff(
        &self,
        workspace_id: &WorkspaceId,
        query: &WorkspaceGitDiffQuery,
    ) -> Result<WorkspaceGitDiff, ApiError> {
        query.validate().map_err(ApiError::Protocol)?;
        let mut state = self.state()?;
        if let Some(diff) = state
            .fixture
            .workspace_git_diffs
            .get(&(workspace_id.clone(), query.clone()))
            .cloned()
        {
            return Ok(diff);
        }
        let workspace = state
            .fixture
            .workspaces
            .iter()
            .find(|workspace| &workspace.id == workspace_id)
            .cloned()
            .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
        let diff = empty_git_diff(&workspace, query);
        state
            .fixture
            .workspace_git_diffs
            .insert((workspace_id.clone(), query.clone()), diff.clone());
        Ok(diff)
    }

    async fn list_runs(&self, workspace_id: &WorkspaceId) -> Result<Vec<Run>, ApiError> {
        self.query(|fixture| {
            fixture
                .runs
                .iter()
                .filter(|run| &run.workspace_id == workspace_id)
                .cloned()
                .collect()
        })
    }

    async fn get_run(&self, run_id: &RunId) -> Result<Run, ApiError> {
        self.query(|fixture| fixture.runs.iter().find(|run| &run.id == run_id).cloned())?
            .ok_or_else(|| not_found("run", run_id.as_str()))
    }

    async fn create_run(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateRun,
        idempotency_key: Option<&str>,
    ) -> Result<Run, ApiError> {
        self.record(
            "create_run",
            workspace_id.to_string(),
            request,
            idempotency_key,
        )?;
        if let Some(run) = self.take_scripted::<Run>("create_run")? {
            upsert_run(&mut self.state()?.fixture.runs, run.clone());
            return Ok(run);
        }
        let request_value = serde_json::to_value(request).map_err(|error| ApiError::Decode {
            context: "mock create_run request".to_owned(),
            detail: error.to_string(),
        })?;
        if let Some(key) = idempotency_key
            && let Some((original, run)) = self
                .state()?
                .run_idempotency
                .get(&(workspace_id.clone(), key.to_owned()))
                .cloned()
        {
            if original == request_value {
                return Ok(run);
            }
            return Err(ApiError::Protocol(
                "mock run idempotency key was reused with a different request".to_owned(),
            ));
        }
        let mut state = self.state()?;
        let workspace = state
            .fixture
            .workspaces
            .iter()
            .find(|workspace| &workspace.id == workspace_id)
            .cloned()
            .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
        if workspace.state.as_str() != "active" {
            return Err(ApiError::Protocol(
                "mock cannot create a run in an archived workspace".to_owned(),
            ));
        }
        if request.title.trim().is_empty() {
            return Err(ApiError::Protocol(
                "mock run title cannot be empty".to_owned(),
            ));
        }
        let run_id = RunId::new(state.next_id("run"));
        let timestamp = state.tick();
        let run = Run {
            id: run_id.clone(),
            workspace_id: workspace_id.clone(),
            title: request.title.trim().to_owned(),
            state: RunState::new("running"),
            root_agent: request.root_agent.clone(),
            root_agent_definition_id: request.root_agent_definition_id.clone(),
            model_profile: request.model_profile.clone(),
            model_selection: None,
            budget_usd: request.budget_usd,
            spent_usd: 0.0,
            version: 1,
            created_at: timestamp.clone(),
            updated_at: timestamp,
            extra: JsonObject::new(),
        };
        state.fixture.runs.push(run.clone());
        let definition_id = request
            .root_agent_definition_id
            .clone()
            .unwrap_or_else(|| AgentDefinitionId::new("agentdef_mock_root"));
        let agent_id = AgentInstanceId::new(state.next_id("agentinst"));
        let agent = AgentInstance {
            id: agent_id.clone(),
            run_id: run_id.clone(),
            definition_id,
            name: request.root_agent.clone(),
            title: request.root_agent.replace('-', " "),
            state: AgentState::new("running"),
            parent_agent_instance_id: None,
            model_profile: request.model_profile.clone(),
            workspace_path: Some(workspace.root_path),
            version: 1,
            created_at: state.tick(),
            updated_at: state.tick(),
            extra: JsonObject::new(),
        };
        state.fixture.agents.push(agent.clone());
        state.append_event(
            workspace_id,
            &run_id,
            "run.created",
            "run",
            run_id.as_str(),
            object(&run),
            None,
            Some(agent_id.clone()),
        );
        state.append_event(
            workspace_id,
            &run_id,
            "agent.instance_created",
            "agent_instance",
            agent_id.as_str(),
            object(&agent),
            None,
            Some(agent_id.clone()),
        );
        state.append_event(
            workspace_id,
            &run_id,
            "run.started",
            "run",
            run_id.as_str(),
            object(&run),
            None,
            Some(agent_id.clone()),
        );
        if let Some(content) = request
            .initial_message
            .as_deref()
            .filter(|content| !content.trim().is_empty())
        {
            append_mock_turn(&mut state, &run, content, Some(agent_id));
        }
        if let Some(key) = idempotency_key {
            state.run_idempotency.insert(
                (workspace_id.clone(), key.to_owned()),
                (request_value, run.clone()),
            );
        }
        Ok(run)
    }

    async fn update_run_model(
        &self,
        run_id: &RunId,
        request: &UpdateRunModel,
    ) -> Result<Run, ApiError> {
        self.record("update_run_model", run_id.to_string(), request, None)?;
        if let Some(run) = self.take_scripted::<Run>("update_run_model")? {
            upsert_run(&mut self.state()?.fixture.runs, run.clone());
            return Ok(run);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let run = state
            .fixture
            .runs
            .iter_mut()
            .find(|run| &run.id == run_id)
            .ok_or_else(|| not_found("run", run_id.as_str()))?;
        run.model_profile = request.model_profile.clone();
        run.model_selection = request.model_selection.clone();
        run.version += 1;
        run.updated_at = timestamp;
        let run = run.clone();
        state.append_event(
            &run.workspace_id,
            &run.id,
            "model.route_selected",
            "run",
            run.id.as_str(),
            BTreeMap::from([
                (
                    "model_profile".to_owned(),
                    Value::String(run.model_profile.clone()),
                ),
                (
                    "model_selection".to_owned(),
                    run.model_selection
                        .clone()
                        .map_or(Value::Null, Value::String),
                ),
            ]),
            None,
            None,
        );
        Ok(run)
    }

    async fn send_message(
        &self,
        run_id: &RunId,
        request: &SendMessage,
    ) -> Result<CommandReceipt, ApiError> {
        self.record(
            "send_message",
            run_id.to_string(),
            request,
            Some(&request.idempotency_key),
        )?;
        if let Some(receipt) = self.take_scripted::<CommandReceipt>("send_message")? {
            return Ok(receipt);
        }
        if request.content.trim().is_empty() {
            return Err(ApiError::Protocol(
                "mock message content cannot be empty".to_owned(),
            ));
        }
        let body = serde_json::to_value(request).map_err(|error| ApiError::Decode {
            context: "mock send_message request".to_owned(),
            detail: error.to_string(),
        })?;
        let key = (run_id.clone(), request.idempotency_key.clone());
        if let Some((original, receipt)) = self.state()?.message_receipts.get(&key).cloned() {
            if original == body {
                return Ok(receipt);
            }
            return Err(ApiError::Protocol(
                "mock message idempotency key was reused with a different request".to_owned(),
            ));
        }
        let mut state = self.state()?;
        let run = state
            .fixture
            .runs
            .iter()
            .find(|run| &run.id == run_id)
            .cloned()
            .ok_or_else(|| not_found("run", run_id.as_str()))?;
        if run.state.is_terminal() {
            return Err(ApiError::Protocol(
                "mock cannot send a message to a terminal run".to_owned(),
            ));
        }
        append_mock_turn(
            &mut state,
            &run,
            request.content.trim(),
            request.addressed_agent_id.clone(),
        );
        let receipt = CommandReceipt {
            accepted: true,
            run_id: run_id.clone(),
            queued_at: state.tick(),
            extra: BTreeMap::from([("mock".to_owned(), Value::Bool(true))]),
        };
        state.message_receipts.insert(key, (body, receipt.clone()));
        Ok(receipt)
    }

    async fn cancel_run(&self, run_id: &RunId) -> Result<Run, ApiError> {
        self.record("cancel_run", run_id.to_string(), &Value::Null, None)?;
        if let Some(run) = self.take_scripted::<Run>("cancel_run")? {
            upsert_run(&mut self.state()?.fixture.runs, run.clone());
            return Ok(run);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let run = state
            .fixture
            .runs
            .iter_mut()
            .find(|run| &run.id == run_id)
            .ok_or_else(|| not_found("run", run_id.as_str()))?;
        run.state = RunState::new("cancelled");
        run.version += 1;
        run.updated_at = timestamp;
        let run = run.clone();
        state.append_event(
            &run.workspace_id,
            &run.id,
            "run.cancel_requested",
            "run",
            run.id.as_str(),
            object(&run),
            None,
            None,
        );
        state.append_event(
            &run.workspace_id,
            &run.id,
            "run.cancelled",
            "run",
            run.id.as_str(),
            object(&run),
            None,
            None,
        );
        Ok(run)
    }

    async fn event_snapshot(
        &self,
        run_id: &RunId,
        after_sequence: u64,
    ) -> Result<Vec<EventEnvelope>, ApiError> {
        self.query(|fixture| {
            fixture
                .events
                .get(run_id)
                .into_iter()
                .flatten()
                .filter(|event| event.sequence > after_sequence)
                .take(fixture.snapshot_page_size)
                .cloned()
                .collect()
        })
    }

    async fn event_stream(
        &self,
        run_id: &RunId,
        after_sequence: u64,
        kinds: &[EventKind],
    ) -> Result<EventStream, ApiError> {
        let mut state = self.state()?;
        let messages = if let Some(script) = state.stream_scripts.remove(run_id) {
            script.into_iter().collect::<Vec<_>>()
        } else {
            let accepted = |event: &&EventEnvelope| {
                event.sequence > after_sequence
                    && (kinds.is_empty() || kinds.iter().any(|kind| kind == &event.event_kind))
            };
            state
                .fixture
                .events
                .get(run_id)
                .into_iter()
                .flatten()
                .filter(accepted)
                .cloned()
                .map(Box::new)
                .map(EventStreamMessage::Event)
                .map(Ok)
                .collect()
        };
        Ok(Box::pin(stream::iter(messages)))
    }

    async fn verify_event_chain(&self, run_id: &RunId) -> Result<EventChainStatus, ApiError> {
        self.query(|fixture| EventChainStatus {
            valid: true,
            failed_event_id: None,
            latest_sequence: fixture
                .events
                .get(run_id)
                .and_then(|events| events.last())
                .map_or(0, |event| event.sequence),
        })
    }

    async fn list_tasks(&self, run_id: &RunId) -> Result<Vec<Task>, ApiError> {
        self.query(|fixture| {
            fixture
                .tasks
                .iter()
                .filter(|task| &task.run_id == run_id)
                .cloned()
                .collect()
        })
    }

    async fn create_task(&self, run_id: &RunId, request: &CreateTask) -> Result<Task, ApiError> {
        self.record("create_task", run_id.to_string(), request, None)?;
        if let Some(task) = self.take_scripted::<Task>("create_task")? {
            upsert_task(&mut self.state()?.fixture.tasks, task.clone());
            return Ok(task);
        }
        if request.title.trim().is_empty() {
            return Err(ApiError::Protocol(
                "mock task title cannot be empty".to_owned(),
            ));
        }
        let mut state = self.state()?;
        let run = state
            .fixture
            .runs
            .iter()
            .find(|run| &run.id == run_id)
            .cloned()
            .ok_or_else(|| not_found("run", run_id.as_str()))?;
        let ordinal = state
            .fixture
            .tasks
            .iter()
            .filter(|task| &task.run_id == run_id)
            .map(|task| task.ordinal)
            .max()
            .unwrap_or(0)
            + 1;
        let timestamp = state.tick();
        let task = Task {
            id: TaskId::new(state.next_id("task")),
            run_id: run_id.clone(),
            title: request.title.trim().to_owned(),
            description: request.description.clone(),
            state: request.state.clone(),
            assignee_agent_instance_id: request.assignee_agent_instance_id.clone(),
            ordinal,
            version: 1,
            created_at: timestamp.clone(),
            updated_at: timestamp,
            extra: JsonObject::new(),
        };
        state.fixture.tasks.push(task.clone());
        state.append_event(
            &run.workspace_id,
            run_id,
            "task.created",
            "task",
            task.id.as_str(),
            object(&task),
            Some(task.id.clone()),
            task.assignee_agent_instance_id.clone(),
        );
        Ok(task)
    }

    async fn update_task(&self, task_id: &TaskId, request: &UpdateTask) -> Result<Task, ApiError> {
        self.record("update_task", task_id.to_string(), request, None)?;
        if let Some(task) = self.take_scripted::<Task>("update_task")? {
            upsert_task(&mut self.state()?.fixture.tasks, task.clone());
            return Ok(task);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let task = state
            .fixture
            .tasks
            .iter_mut()
            .find(|task| &task.id == task_id)
            .ok_or_else(|| not_found("task", task_id.as_str()))?;
        if let Some(title) = request.title.as_deref() {
            if title.trim().is_empty() {
                return Err(ApiError::Protocol(
                    "mock task title cannot be empty".to_owned(),
                ));
            }
            task.title = title.trim().to_owned();
        }
        if let Some(description) = request.description.as_ref() {
            task.description = description.clone();
        }
        if let Some(task_state) = request.state.as_ref() {
            task.state = task_state.clone();
        }
        if let Some(assignee) = request.assignee_agent_instance_id.as_ref() {
            task.assignee_agent_instance_id = assignee.clone();
        }
        task.version += 1;
        task.updated_at = timestamp;
        let task = task.clone();
        let run = state
            .fixture
            .runs
            .iter()
            .find(|run| run.id == task.run_id)
            .cloned()
            .ok_or_else(|| not_found("run", task.run_id.as_str()))?;
        let event_kind = task_event_kind(task.state.as_str());
        state.append_event(
            &run.workspace_id,
            &run.id,
            event_kind,
            "task",
            task.id.as_str(),
            object(&task),
            Some(task.id.clone()),
            task.assignee_agent_instance_id.clone(),
        );
        Ok(task)
    }

    async fn delete_task(&self, task_id: &TaskId) -> Result<Task, ApiError> {
        self.record("delete_task", task_id.to_string(), &Value::Null, None)?;
        if let Some(task) = self.take_scripted::<Task>("delete_task")? {
            self.state()?
                .fixture
                .tasks
                .retain(|item| item.id != task.id);
            return Ok(task);
        }
        let mut state = self.state()?;
        let index = state
            .fixture
            .tasks
            .iter()
            .position(|task| &task.id == task_id)
            .ok_or_else(|| not_found("task", task_id.as_str()))?;
        let task = state.fixture.tasks.remove(index);
        let run = state
            .fixture
            .runs
            .iter()
            .find(|run| run.id == task.run_id)
            .cloned()
            .ok_or_else(|| not_found("run", task.run_id.as_str()))?;
        state.append_event(
            &run.workspace_id,
            &run.id,
            "task.removed",
            "task",
            task.id.as_str(),
            object(&task),
            Some(task.id.clone()),
            task.assignee_agent_instance_id.clone(),
        );
        Ok(task)
    }

    async fn list_agents(&self, run_id: &RunId) -> Result<Vec<AgentInstance>, ApiError> {
        self.query(|fixture| {
            fixture
                .agents
                .iter()
                .filter(|agent| &agent.run_id == run_id)
                .cloned()
                .collect()
        })
    }

    async fn list_teams(&self, run_id: &RunId) -> Result<Vec<TeamInstance>, ApiError> {
        self.query(|fixture| {
            fixture
                .teams
                .iter()
                .filter(|team| &team.run_id == run_id)
                .cloned()
                .collect()
        })
    }

    async fn list_agent_definitions(&self) -> Result<Vec<AgentDefinition>, ApiError> {
        self.query(|fixture| fixture.agent_definitions.clone())
    }

    async fn get_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
    ) -> Result<AgentDefinition, ApiError> {
        self.query(|fixture| {
            fixture
                .agent_definitions
                .iter()
                .find(|item| item.id.as_ref() == Some(definition_id))
                .cloned()
        })?
        .ok_or_else(|| not_found("agent definition", definition_id.as_str()))
    }

    async fn create_agent_definition(
        &self,
        definition: &AgentDefinition,
    ) -> Result<AgentDefinition, ApiError> {
        self.record(
            "create_agent_definition",
            "agent-definitions",
            definition,
            None,
        )?;
        if let Some(definition) =
            self.take_scripted::<AgentDefinition>("create_agent_definition")?
        {
            upsert_definition(
                &mut self.state()?.fixture.agent_definitions,
                definition.clone(),
            );
            return Ok(definition);
        }
        if definition.name.trim().is_empty() {
            return Err(ApiError::Protocol(
                "mock agent definition name cannot be empty".to_owned(),
            ));
        }
        let mut state = self.state()?;
        let mut created = definition.clone();
        created.id = Some(AgentDefinitionId::new(state.next_id("agentdef")));
        created.version = Some("1".to_owned());
        if created.status.trim().is_empty() {
            created.status = "active".to_owned();
        }
        state.fixture.agent_definitions.push(created.clone());
        Ok(created)
    }

    async fn replace_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
        definition: &AgentDefinition,
    ) -> Result<AgentDefinition, ApiError> {
        self.record(
            "replace_agent_definition",
            definition_id.to_string(),
            definition,
            None,
        )?;
        if let Some(definition) =
            self.take_scripted::<AgentDefinition>("replace_agent_definition")?
        {
            upsert_definition(
                &mut self.state()?.fixture.agent_definitions,
                definition.clone(),
            );
            return Ok(definition);
        }
        let mut state = self.state()?;
        let current = state
            .fixture
            .agent_definitions
            .iter()
            .find(|item| item.id.as_ref() == Some(definition_id))
            .cloned()
            .ok_or_else(|| not_found("agent definition", definition_id.as_str()))?;
        if definition.name != current.name {
            return Err(ApiError::Protocol(
                "mock agent definition replacement cannot rename the definition".to_owned(),
            ));
        }
        let mut replaced = definition.clone();
        replaced.id = Some(definition_id.clone());
        replaced.version = Some(increment_string_version(current.version.as_deref()));
        upsert_definition(&mut state.fixture.agent_definitions, replaced.clone());
        Ok(replaced)
    }

    async fn retire_agent_definition(
        &self,
        definition_id: &AgentDefinitionId,
    ) -> Result<AgentDefinition, ApiError> {
        self.record(
            "retire_agent_definition",
            definition_id.to_string(),
            &Value::Null,
            None,
        )?;
        if let Some(definition) =
            self.take_scripted::<AgentDefinition>("retire_agent_definition")?
        {
            upsert_definition(
                &mut self.state()?.fixture.agent_definitions,
                definition.clone(),
            );
            return Ok(definition);
        }
        let mut state = self.state()?;
        let definition = state
            .fixture
            .agent_definitions
            .iter_mut()
            .find(|item| item.id.as_ref() == Some(definition_id))
            .ok_or_else(|| not_found("agent definition", definition_id.as_str()))?;
        definition.status = "retired".to_owned();
        definition.version = Some(increment_string_version(definition.version.as_deref()));
        Ok(definition.clone())
    }

    async fn list_contexts(&self, run_id: &RunId) -> Result<Vec<ContextManifest>, ApiError> {
        self.query(|fixture| {
            fixture
                .contexts
                .iter()
                .filter(|item| &item.run_id == run_id)
                .cloned()
                .collect()
        })
    }

    async fn list_executions(&self, run_id: &RunId) -> Result<Vec<ExecutionJob>, ApiError> {
        self.query(|fixture| {
            fixture
                .executions
                .iter()
                .filter(|item| &item.run_id == run_id)
                .cloned()
                .collect()
        })
    }

    async fn list_approvals(&self, filter: &ApprovalFilter) -> Result<Vec<Approval>, ApiError> {
        self.query(|fixture| {
            fixture
                .approvals
                .iter()
                .filter(|approval| {
                    filter
                        .run_id
                        .as_ref()
                        .is_none_or(|run_id| &approval.run_id == run_id)
                        && filter
                            .state
                            .as_ref()
                            .is_none_or(|state| approval.state.as_str() == state)
                })
                .cloned()
                .collect()
        })
    }

    async fn decide_approval(
        &self,
        approval_id: &ApprovalId,
        request: &DecideApproval,
    ) -> Result<Approval, ApiError> {
        self.record("decide_approval", approval_id.to_string(), request, None)?;
        if let Some(approval) = self.take_scripted::<Approval>("decide_approval")? {
            upsert_approval(&mut self.state()?.fixture.approvals, approval.clone());
            return Ok(approval);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let approval = state
            .fixture
            .approvals
            .iter_mut()
            .find(|approval| &approval.id == approval_id)
            .ok_or_else(|| not_found("approval", approval_id.as_str()))?;
        if approval.state.as_str() != "pending" {
            return Err(ApiError::Protocol(
                "mock approval is no longer pending".to_owned(),
            ));
        }
        approval.state = ApprovalState::new(match request.decision {
            ApprovalChoice::Approve => "approved",
            ApprovalChoice::Deny => "denied",
        });
        approval.decided_at = Some(timestamp);
        approval.decision_comment = request.comment.clone();
        let approval = approval.clone();
        state.append_event(
            &approval.workspace_id,
            &approval.run_id,
            "approval.decided",
            "approval",
            approval.id.as_str(),
            BTreeMap::from([
                (
                    "approval_id".to_owned(),
                    Value::String(approval.id.to_string()),
                ),
                (
                    "decision".to_owned(),
                    Value::String(match request.decision {
                        ApprovalChoice::Approve => "approve".to_owned(),
                        ApprovalChoice::Deny => "deny".to_owned(),
                    }),
                ),
                (
                    "scope".to_owned(),
                    Value::String(match request.scope {
                        ApprovalScope::Once => "once".to_owned(),
                        ApprovalScope::Run => "run".to_owned(),
                        ApprovalScope::Workspace => "workspace".to_owned(),
                    }),
                ),
            ]),
            None,
            None,
        );
        Ok(approval)
    }

    async fn list_models(&self) -> Result<Vec<ModelEntry>, ApiError> {
        self.query(|fixture| fixture.models.clone())
    }

    async fn list_model_providers(&self) -> Result<Vec<ModelProvider>, ApiError> {
        self.query(|fixture| fixture.model_providers.clone())
    }

    async fn discover_models(&self, provider: &str) -> Result<Vec<DiscoveredModel>, ApiError> {
        self.query(|fixture| {
            fixture
                .discovered_models
                .get(provider)
                .cloned()
                .unwrap_or_default()
        })
    }

    async fn register_model(&self, request: &RegisterModel) -> Result<ModelEntry, ApiError> {
        self.record("register_model", "models", request, None)?;
        if let Some(model) = self.take_scripted::<ModelEntry>("register_model")? {
            upsert_model(&mut self.state()?.fixture.models, model.clone());
            return Ok(model);
        }
        let mut state = self.state()?;
        if state
            .fixture
            .models
            .iter()
            .any(|model| model.provider == request.provider && model.model == request.model)
        {
            return Err(ApiError::Protocol(
                "mock model route already exists".to_owned(),
            ));
        }
        let model = ModelEntry {
            provider: request.provider.clone(),
            model: request.model.clone(),
            profiles: request.profiles.clone(),
            capabilities: request.capabilities.clone(),
            context_tokens: request.context_tokens,
            local: request.provider == "ollama" || request.provider == "mock",
            enabled: true,
            healthy: true,
            priority: request.priority,
            cost_input_per_million: request.cost_input_per_million,
            cost_output_per_million: request.cost_output_per_million,
            metadata: request.metadata.clone(),
            extra: JsonObject::new(),
        };
        state.fixture.models.push(model.clone());
        let model_count = state
            .fixture
            .models
            .iter()
            .filter(|model| model.provider == request.provider)
            .count() as u64;
        if let Some(provider) = state
            .fixture
            .model_providers
            .iter_mut()
            .find(|provider| provider.id == request.provider)
        {
            provider.model_count = model_count;
        }
        Ok(model)
    }

    async fn update_model(
        &self,
        provider: &str,
        model: &str,
        request: &UpdateModel,
    ) -> Result<ModelEntry, ApiError> {
        self.record("update_model", format!("{provider}:{model}"), request, None)?;
        if let Some(model_entry) = self.take_scripted::<ModelEntry>("update_model")? {
            upsert_model(&mut self.state()?.fixture.models, model_entry.clone());
            return Ok(model_entry);
        }
        let mut state = self.state()?;
        let model_entry = state
            .fixture
            .models
            .iter_mut()
            .find(|entry| entry.provider == provider && entry.model == model)
            .ok_or_else(|| not_found("model route", &format!("{provider}:{model}")))?;
        if let Some(value) = request.enabled {
            model_entry.enabled = value;
        }
        if let Some(value) = request.healthy {
            model_entry.healthy = value;
        }
        if let Some(value) = request.priority {
            model_entry.priority = value;
        }
        if let Some(value) = request.context_tokens {
            model_entry.context_tokens = value;
        }
        if let Some(value) = request.profiles.as_ref() {
            model_entry.profiles = value.clone();
        }
        if let Some(value) = request.capabilities.as_ref() {
            model_entry.capabilities = value.clone();
        }
        Ok(model_entry.clone())
    }

    async fn remove_model(&self, provider: &str, model: &str) -> Result<RemovedModel, ApiError> {
        self.record(
            "remove_model",
            format!("{provider}:{model}"),
            &Value::Null,
            None,
        )?;
        if let Some(removed) = self.take_scripted::<RemovedModel>("remove_model")? {
            if removed.removed {
                self.state()?
                    .fixture
                    .models
                    .retain(|entry| entry.provider != provider || entry.model != model);
            }
            return Ok(removed);
        }
        let mut state = self.state()?;
        let before = state.fixture.models.len();
        state
            .fixture
            .models
            .retain(|entry| entry.provider != provider || entry.model != model);
        let removed = state.fixture.models.len() != before;
        let model_count = state
            .fixture
            .models
            .iter()
            .filter(|entry| entry.provider == provider)
            .count() as u64;
        if let Some(provider_entry) = state
            .fixture
            .model_providers
            .iter_mut()
            .find(|entry| entry.id == provider)
        {
            provider_entry.model_count = model_count;
        }
        Ok(RemovedModel {
            provider: provider.to_owned(),
            model: model.to_owned(),
            removed,
        })
    }

    async fn refresh_model(&self, provider: &str, model: &str) -> Result<ModelEntry, ApiError> {
        self.record(
            "refresh_model",
            format!("{provider}:{model}"),
            &Value::Null,
            None,
        )?;
        if let Some(model_entry) = self.take_scripted::<ModelEntry>("refresh_model")? {
            upsert_model(&mut self.state()?.fixture.models, model_entry.clone());
            return Ok(model_entry);
        }
        let mut state = self.state()?;
        let model_entry = state
            .fixture
            .models
            .iter_mut()
            .find(|entry| entry.provider == provider && entry.model == model)
            .ok_or_else(|| not_found("model route", &format!("{provider}:{model}")))?;
        model_entry.healthy = true;
        model_entry.metadata.insert(
            "last_refreshed_at".to_owned(),
            Value::String(mock_timestamp(0)),
        );
        Ok(model_entry.clone())
    }

    async fn model_health(&self) -> Result<Vec<JsonObject>, ApiError> {
        self.query(|fixture| fixture.model_health.clone())
    }

    async fn model_leases(&self) -> Result<JsonObject, ApiError> {
        self.query(|fixture| fixture.model_leases.clone())
    }

    async fn list_artifacts(
        &self,
        workspace_id: &WorkspaceId,
        run_id: Option<&RunId>,
    ) -> Result<Vec<Artifact>, ApiError> {
        self.query(|fixture| {
            fixture
                .artifacts
                .iter()
                .filter(|artifact| {
                    &artifact.workspace_id == workspace_id
                        && run_id.is_none_or(|run_id| artifact.run_id.as_ref() == Some(run_id))
                })
                .cloned()
                .collect()
        })
    }

    async fn create_artifact(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateArtifact,
    ) -> Result<Artifact, ApiError> {
        self.record("create_artifact", workspace_id.to_string(), request, None)?;
        if let Some(artifact) = self.take_scripted::<Artifact>("create_artifact")? {
            let mut state = self.state()?;
            upsert_artifact(&mut state.fixture.artifacts, artifact.clone());
            let bytes = request.content.as_bytes().to_vec();
            state
                .fixture
                .artifact_bytes
                .insert(artifact.id.clone(), bytes.clone());
            state
                .fixture
                .artifact_previews
                .insert(artifact.id.clone(), bytes);
            state
                .fixture
                .artifact_states
                .entry(artifact.id.clone())
                .or_insert_with(|| empty_artifact_state(&artifact.id));
            return Ok(artifact);
        }
        let mut state = self.state()?;
        if !state
            .fixture
            .workspaces
            .iter()
            .any(|workspace| &workspace.id == workspace_id)
        {
            return Err(not_found("workspace", workspace_id.as_str()));
        }
        if let Some(run_id) = request.run_id.as_ref()
            && !state.fixture.runs.iter().any(|run| &run.id == run_id)
        {
            return Err(not_found("run", run_id.as_str()));
        }
        let bytes = request.content.as_bytes().to_vec();
        let artifact = Artifact {
            id: ArtifactId::new(state.next_id("artifact")),
            workspace_id: workspace_id.clone(),
            run_id: request.run_id.clone(),
            name: request.name.clone(),
            media_type: request.media_type.clone(),
            sha256: mock_digest(&bytes),
            size_bytes: bytes.len() as u64,
            metadata: BTreeMap::from([("mock".to_owned(), Value::Bool(true))]),
            created_at: state.tick(),
            extra: JsonObject::new(),
        };
        state.fixture.artifacts.push(artifact.clone());
        state
            .fixture
            .artifact_bytes
            .insert(artifact.id.clone(), bytes.clone());
        state
            .fixture
            .artifact_previews
            .insert(artifact.id.clone(), bytes);
        state
            .fixture
            .artifact_states
            .insert(artifact.id.clone(), empty_artifact_state(&artifact.id));
        if let Some(run_id) = artifact.run_id.as_ref() {
            state.append_event(
                workspace_id,
                run_id,
                "artifact.created",
                "artifact",
                artifact.id.as_str(),
                object(&artifact),
                None,
                None,
            );
        }
        Ok(artifact)
    }

    async fn artifact_state(&self, artifact_id: &ArtifactId) -> Result<ArtifactState, ApiError> {
        self.query(|fixture| fixture.artifact_states.get(artifact_id).cloned())?
            .ok_or_else(|| not_found("artifact state", artifact_id.as_str()))
    }

    async fn update_artifact_state(
        &self,
        artifact_id: &ArtifactId,
        request: &UpdateArtifactState,
    ) -> Result<ArtifactState, ApiError> {
        self.record(
            "update_artifact_state",
            artifact_id.to_string(),
            request,
            None,
        )?;
        if let Some(artifact_state) =
            self.take_scripted::<ArtifactState>("update_artifact_state")?
        {
            self.state()?
                .fixture
                .artifact_states
                .insert(artifact_id.clone(), artifact_state.clone());
            return Ok(artifact_state);
        }
        let mut state = self.state()?;
        let artifact = state
            .fixture
            .artifacts
            .iter()
            .find(|artifact| &artifact.id == artifact_id)
            .cloned()
            .ok_or_else(|| not_found("artifact", artifact_id.as_str()))?;
        let timestamp = state.tick();
        let interaction_event_id = EventId::new(state.next_id("evt"));
        let artifact_state = state
            .fixture
            .artifact_states
            .entry(artifact_id.clone())
            .or_insert_with(|| empty_artifact_state(artifact_id));
        if request
            .base_revision
            .is_some_and(|revision| revision != artifact_state.revision)
        {
            return Err(ApiError::Protocol(format!(
                "mock artifact revision conflict: expected {}, received {:?}",
                artifact_state.revision, request.base_revision
            )));
        }
        artifact_state.revision += 1;
        for (key, value) in &request.patch {
            artifact_state.values.insert(key.clone(), value.clone());
            artifact_state
                .draft_values
                .insert(key.clone(), value.clone());
        }
        artifact_state.dirty = artifact_state.draft_values != artifact_state.committed_values;
        artifact_state.updated_at = Some(timestamp.clone());
        artifact_state.interactions.push(ArtifactInteraction {
            event_id: interaction_event_id,
            sequence: artifact_state.revision,
            occurred_at: timestamp,
            patch: request.patch.clone(),
            interaction: request.interaction.clone(),
            actor: Actor {
                kind: "operator".to_owned(),
                id: "mock-operator".to_owned(),
                extra: JsonObject::new(),
            },
            extra: JsonObject::new(),
        });
        let artifact_state = artifact_state.clone();
        if let Some(run_id) = artifact.run_id.as_ref() {
            state.append_event(
                &artifact.workspace_id,
                run_id,
                "artifact.interaction_recorded",
                "artifact",
                artifact.id.as_str(),
                object(&artifact_state),
                None,
                None,
            );
        }
        Ok(artifact_state)
    }

    async fn commit_artifact_state(
        &self,
        artifact_id: &ArtifactId,
        request: &CommitArtifactState,
    ) -> Result<ArtifactState, ApiError> {
        self.record(
            "commit_artifact_state",
            artifact_id.to_string(),
            request,
            None,
        )?;
        if let Some(artifact_state) =
            self.take_scripted::<ArtifactState>("commit_artifact_state")?
        {
            self.state()?
                .fixture
                .artifact_states
                .insert(artifact_id.clone(), artifact_state.clone());
            return Ok(artifact_state);
        }
        let mut state = self.state()?;
        let artifact = state
            .fixture
            .artifacts
            .iter()
            .find(|artifact| &artifact.id == artifact_id)
            .cloned()
            .ok_or_else(|| not_found("artifact", artifact_id.as_str()))?;
        let timestamp = state.tick();
        let event_id = EventId::new(state.next_id("evt"));
        let artifact_state = state
            .fixture
            .artifact_states
            .entry(artifact_id.clone())
            .or_insert_with(|| empty_artifact_state(artifact_id));
        artifact_state.committed_values = artifact_state.draft_values.clone();
        artifact_state.values = artifact_state.draft_values.clone();
        artifact_state.committed_revision = artifact_state.revision;
        artifact_state.dirty = false;
        artifact_state.updated_at = Some(timestamp);
        artifact_state.commit_event_id = Some(event_id);
        let artifact_state = artifact_state.clone();
        if let Some(run_id) = artifact.run_id.as_ref() {
            state.append_event(
                &artifact.workspace_id,
                run_id,
                "artifact.state_committed",
                "artifact",
                artifact.id.as_str(),
                BTreeMap::from([
                    (
                        "artifact_id".to_owned(),
                        Value::String(artifact.id.to_string()),
                    ),
                    (
                        "state".to_owned(),
                        serde_json::to_value(&artifact_state.values).unwrap_or(Value::Null),
                    ),
                    (
                        "send_to_agent".to_owned(),
                        Value::Bool(request.send_to_agent),
                    ),
                ]),
                None,
                request.addressed_agent_id.clone(),
            );
        }
        Ok(artifact_state)
    }

    async fn download_artifact(&self, artifact_id: &ArtifactId) -> Result<Vec<u8>, ApiError> {
        self.query(|fixture| fixture.artifact_bytes.get(artifact_id).cloned())?
            .ok_or_else(|| not_found("artifact bytes", artifact_id.as_str()))
    }

    async fn preview_artifact(&self, artifact_id: &ArtifactId) -> Result<Vec<u8>, ApiError> {
        self.query(|fixture| fixture.artifact_previews.get(artifact_id).cloned())?
            .ok_or_else(|| not_found("artifact preview", artifact_id.as_str()))
    }

    async fn list_knowledge_bases(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<Vec<KnowledgeBase>, ApiError> {
        self.query(|fixture| {
            fixture
                .knowledge_bases
                .iter()
                .filter(|item| &item.workspace_id == workspace_id)
                .cloned()
                .collect()
        })
    }

    async fn create_knowledge_base(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateKnowledgeBase,
    ) -> Result<KnowledgeBase, ApiError> {
        self.record(
            "create_knowledge_base",
            workspace_id.to_string(),
            request,
            None,
        )?;
        if let Some(knowledge_base) =
            self.take_scripted::<KnowledgeBase>("create_knowledge_base")?
        {
            upsert_knowledge_base(
                &mut self.state()?.fixture.knowledge_bases,
                knowledge_base.clone(),
            );
            return Ok(knowledge_base);
        }
        let mut state = self.state()?;
        if !state
            .fixture
            .workspaces
            .iter()
            .any(|workspace| &workspace.id == workspace_id)
        {
            return Err(not_found("workspace", workspace_id.as_str()));
        }
        if request.name.trim().is_empty() {
            return Err(ApiError::Protocol(
                "mock knowledge-base name cannot be empty".to_owned(),
            ));
        }
        let timestamp = state.tick();
        let knowledge_base = KnowledgeBase {
            id: KnowledgeBaseId::new(state.next_id("kb")),
            workspace_id: workspace_id.clone(),
            name: request.name.trim().to_owned(),
            kind: request.kind.clone(),
            source: request.source.clone(),
            status: "ready".to_owned(),
            attached: false,
            permissions: request.permissions.clone(),
            retrieval: request.retrieval.clone(),
            memory_write_mode: request.memory_write_mode.clone(),
            size_bytes: 0,
            created_at: timestamp.clone(),
            updated_at: timestamp,
            extra: JsonObject::new(),
        };
        state.fixture.knowledge_bases.push(knowledge_base.clone());
        Ok(knowledge_base)
    }

    async fn update_knowledge_base(
        &self,
        knowledge_base_id: &KnowledgeBaseId,
        request: &UpdateKnowledgeBase,
    ) -> Result<KnowledgeBase, ApiError> {
        self.record(
            "update_knowledge_base",
            knowledge_base_id.to_string(),
            request,
            None,
        )?;
        if let Some(knowledge_base) =
            self.take_scripted::<KnowledgeBase>("update_knowledge_base")?
        {
            upsert_knowledge_base(
                &mut self.state()?.fixture.knowledge_bases,
                knowledge_base.clone(),
            );
            return Ok(knowledge_base);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let knowledge_base = state
            .fixture
            .knowledge_bases
            .iter_mut()
            .find(|item| &item.id == knowledge_base_id)
            .ok_or_else(|| not_found("knowledge base", knowledge_base_id.as_str()))?;
        if let Some(attached) = request.attached {
            knowledge_base.attached = attached;
        }
        if let Some(retrieval) = request.retrieval.as_ref() {
            knowledge_base.retrieval = retrieval.clone();
        }
        if let Some(mode) = request.memory_write_mode.as_ref() {
            knowledge_base.memory_write_mode = mode.clone();
        }
        if request.reindex {
            knowledge_base.status = "ready".to_owned();
            knowledge_base.extra.insert(
                "last_reindexed_at".to_owned(),
                Value::String(timestamp.clone()),
            );
        }
        knowledge_base.updated_at = timestamp;
        Ok(knowledge_base.clone())
    }

    async fn list_schedules(
        &self,
        workspace_id: &WorkspaceId,
        include_archived: bool,
    ) -> Result<Vec<Schedule>, ApiError> {
        self.query(|fixture| {
            fixture
                .schedules
                .iter()
                .filter(|item| {
                    &item.workspace_id == workspace_id
                        && (include_archived || item.status.as_str() != "archived")
                })
                .cloned()
                .collect()
        })
    }

    async fn create_schedule(
        &self,
        workspace_id: &WorkspaceId,
        request: &CreateSchedule,
    ) -> Result<Schedule, ApiError> {
        self.record("create_schedule", workspace_id.to_string(), request, None)?;
        if let Some(schedule) = self.take_scripted::<Schedule>("create_schedule")? {
            upsert_schedule(&mut self.state()?.fixture.schedules, schedule.clone());
            return Ok(schedule);
        }
        let mut state = self.state()?;
        let workspace = state
            .fixture
            .workspaces
            .iter()
            .find(|workspace| &workspace.id == workspace_id)
            .cloned()
            .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
        if workspace.state.as_str() != "active" {
            return Err(ApiError::Protocol(
                "mock cannot create a schedule in an archived workspace".to_owned(),
            ));
        }
        let timestamp = state.tick();
        let schedule = Schedule {
            id: ScheduleId::new(state.next_id("schedule")),
            workspace_id: workspace_id.clone(),
            title: request.title.clone(),
            prompt: request.prompt.clone(),
            mode: request.mode.clone(),
            agent_definition_id: request.agent_definition_id.clone(),
            model_profile: request.model_profile.clone(),
            model_selection: request.model_selection.clone(),
            budget_usd: request.budget_usd,
            enabled: request.enabled,
            status: ScheduleStatus::new(if request.enabled { "active" } else { "paused" }),
            schedule: request.schedule.clone(),
            next_run_at: request
                .enabled
                .then(|| next_schedule_time(&request.schedule)),
            last_run_at: None,
            last_run_id: None,
            last_error: None,
            version: 1,
            created_at: timestamp.clone(),
            updated_at: timestamp,
            archived_at: None,
            extra: JsonObject::new(),
        };
        state.fixture.schedules.push(schedule.clone());
        Ok(schedule)
    }

    async fn update_schedule(
        &self,
        schedule_id: &ScheduleId,
        request: &UpdateSchedule,
    ) -> Result<Schedule, ApiError> {
        self.record("update_schedule", schedule_id.to_string(), request, None)?;
        if let Some(schedule) = self.take_scripted::<Schedule>("update_schedule")? {
            upsert_schedule(&mut self.state()?.fixture.schedules, schedule.clone());
            return Ok(schedule);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let schedule = state
            .fixture
            .schedules
            .iter_mut()
            .find(|item| &item.id == schedule_id)
            .ok_or_else(|| not_found("schedule", schedule_id.as_str()))?;
        if let Some(value) = request.title.as_ref() {
            schedule.title = value.clone();
        }
        if let Some(value) = request.prompt.as_ref() {
            schedule.prompt = value.clone();
        }
        if let Some(value) = request.mode.as_ref() {
            schedule.mode = value.clone();
        }
        if let Some(value) = request.agent_definition_id.as_ref() {
            schedule.agent_definition_id = value.clone();
        }
        if let Some(value) = request.model_profile.as_ref() {
            schedule.model_profile = value.clone();
        }
        if let Some(value) = request.model_selection.as_ref() {
            schedule.model_selection = value.clone();
        }
        if let Some(value) = request.budget_usd {
            schedule.budget_usd = value;
        }
        if let Some(value) = request.enabled {
            schedule.enabled = value;
            schedule.status = ScheduleStatus::new(if value { "active" } else { "paused" });
        }
        if let Some(value) = request.schedule.as_ref() {
            schedule.schedule = value.clone();
        }
        schedule.next_run_at = schedule
            .enabled
            .then(|| next_schedule_time(&schedule.schedule));
        schedule.version += 1;
        schedule.updated_at = timestamp;
        Ok(schedule.clone())
    }

    async fn archive_schedule(&self, schedule_id: &ScheduleId) -> Result<Schedule, ApiError> {
        self.record(
            "archive_schedule",
            schedule_id.to_string(),
            &Value::Null,
            None,
        )?;
        if let Some(schedule) = self.take_scripted::<Schedule>("archive_schedule")? {
            upsert_schedule(&mut self.state()?.fixture.schedules, schedule.clone());
            return Ok(schedule);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let schedule = state
            .fixture
            .schedules
            .iter_mut()
            .find(|item| &item.id == schedule_id)
            .ok_or_else(|| not_found("schedule", schedule_id.as_str()))?;
        schedule.enabled = false;
        schedule.status = ScheduleStatus::new("archived");
        schedule.next_run_at = None;
        schedule.archived_at = Some(timestamp.clone());
        schedule.updated_at = timestamp;
        schedule.version += 1;
        Ok(schedule.clone())
    }

    async fn set_schedule_enabled(
        &self,
        schedule_id: &ScheduleId,
        enabled: bool,
    ) -> Result<Schedule, ApiError> {
        self.record(
            "set_schedule_enabled",
            schedule_id.to_string(),
            &serde_json::json!({ "enabled": enabled }),
            None,
        )?;
        if let Some(schedule) = self.take_scripted::<Schedule>("set_schedule_enabled")? {
            upsert_schedule(&mut self.state()?.fixture.schedules, schedule.clone());
            return Ok(schedule);
        }
        let mut state = self.state()?;
        let timestamp = state.tick();
        let schedule = state
            .fixture
            .schedules
            .iter_mut()
            .find(|item| &item.id == schedule_id)
            .ok_or_else(|| not_found("schedule", schedule_id.as_str()))?;
        if schedule.status.as_str() == "archived" {
            return Err(ApiError::Protocol(
                "mock archived schedule cannot be enabled or paused".to_owned(),
            ));
        }
        schedule.enabled = enabled;
        schedule.status = ScheduleStatus::new(if enabled { "active" } else { "paused" });
        schedule.next_run_at = enabled.then(|| next_schedule_time(&schedule.schedule));
        schedule.updated_at = timestamp;
        schedule.version += 1;
        Ok(schedule.clone())
    }

    async fn run_schedule_now(&self, schedule_id: &ScheduleId) -> Result<Run, ApiError> {
        self.record(
            "run_schedule_now",
            schedule_id.to_string(),
            &Value::Null,
            None,
        )?;
        if let Some(run) = self.take_scripted::<Run>("run_schedule_now")? {
            upsert_run(&mut self.state()?.fixture.runs, run.clone());
            return Ok(run);
        }
        let mut state = self.state()?;
        let schedule = state
            .fixture
            .schedules
            .iter()
            .find(|item| &item.id == schedule_id)
            .cloned()
            .ok_or_else(|| not_found("schedule", schedule_id.as_str()))?;
        if schedule.status.as_str() == "archived" {
            return Err(ApiError::Protocol(
                "mock archived schedule cannot run".to_owned(),
            ));
        }
        let run_id = RunId::new(state.next_id("run"));
        let timestamp = state.tick();
        let run = Run {
            id: run_id.clone(),
            workspace_id: schedule.workspace_id.clone(),
            title: format!("{} · manual run", schedule.title),
            state: RunState::new("running"),
            root_agent: "scheduled-agent".to_owned(),
            root_agent_definition_id: Some(schedule.agent_definition_id.clone()),
            model_profile: schedule.model_profile.clone(),
            model_selection: schedule.model_selection.clone(),
            budget_usd: schedule.budget_usd,
            spent_usd: 0.0,
            version: 1,
            created_at: timestamp.clone(),
            updated_at: timestamp.clone(),
            extra: BTreeMap::from([(
                "schedule_id".to_owned(),
                Value::String(schedule.id.to_string()),
            )]),
        };
        state.fixture.runs.push(run.clone());
        let schedule_updated_at = state.tick();
        if let Some(stored) = state
            .fixture
            .schedules
            .iter_mut()
            .find(|item| &item.id == schedule_id)
        {
            stored.last_run_at = Some(timestamp);
            stored.last_run_id = Some(run_id.clone());
            stored.version += 1;
            stored.updated_at = schedule_updated_at;
        }
        state.append_event(
            &run.workspace_id,
            &run.id,
            "run.created",
            "run",
            run.id.as_str(),
            object(&run),
            None,
            None,
        );
        state.append_event(
            &run.workspace_id,
            &run.id,
            "turn.started",
            "run",
            run.id.as_str(),
            BTreeMap::from([("content".to_owned(), Value::String(schedule.prompt))]),
            None,
            None,
        );
        Ok(run)
    }

    async fn list_tools(&self) -> Result<Vec<ToolManifest>, ApiError> {
        self.query(|fixture| fixture.tools.clone())
    }

    async fn update_tool(
        &self,
        tool_name: &str,
        request: &UpdateTool,
    ) -> Result<ToolManifest, ApiError> {
        self.record("update_tool", tool_name, request, None)?;
        if let Some(tool) = self.take_scripted::<ToolManifest>("update_tool")? {
            upsert_tool(&mut self.state()?.fixture.tools, tool.clone());
            return Ok(tool);
        }
        let mut state = self.state()?;
        let tool = state
            .fixture
            .tools
            .iter_mut()
            .find(|tool| tool.name == tool_name)
            .ok_or_else(|| not_found("tool", tool_name))?;
        tool.enabled = request.enabled;
        Ok(tool.clone())
    }

    async fn list_files(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<Vec<FileEntry>, ApiError> {
        if !path.is_empty() {
            validate_mock_path(path)?;
        }
        let state = self.state()?;
        if !state
            .fixture
            .workspaces
            .iter()
            .any(|workspace| &workspace.id == workspace_id)
        {
            return Err(not_found("workspace", workspace_id.as_str()));
        }
        Ok(state
            .fixture
            .files
            .get(&(workspace_id.clone(), path.to_owned()))
            .cloned()
            .unwrap_or_default())
    }

    async fn read_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<FileContents, ApiError> {
        validate_mock_path(path)?;
        let state = self.state()?;
        if let Some(contents) = state
            .fixture
            .file_contents
            .get(&(workspace_id.clone(), path.to_owned()))
            .cloned()
        {
            return Ok(contents);
        }
        let bytes = state
            .fixture
            .binary_files
            .get(&(workspace_id.clone(), path.to_owned()))
            .cloned()
            .ok_or_else(|| not_found("file", path))?;
        let content = String::from_utf8(bytes).map_err(|_| {
            ApiError::Protocol(format!("mock file {path:?} does not contain UTF-8 text"))
        })?;
        Ok(FileContents {
            path: path.to_owned(),
            content,
            extra: JsonObject::new(),
        })
    }

    async fn write_file(
        &self,
        workspace_id: &WorkspaceId,
        request: &WriteFile,
    ) -> Result<FileEntry, ApiError> {
        self.record("write_file", workspace_id.to_string(), request, None)?;
        if let Some(entry) = self.take_scripted::<FileEntry>("write_file")? {
            install_file_entry(
                &mut self.state()?.fixture,
                workspace_id,
                entry.clone(),
                Some(request.content.as_bytes().to_vec()),
            );
            return Ok(entry);
        }
        validate_mock_path(&request.path)?;
        let mut state = self.state()?;
        require_active_workspace(&state.fixture, workspace_id)?;
        let entry = FileEntry {
            path: request.path.clone(),
            kind: "file".to_owned(),
            size_bytes: request.content.len() as u64,
            modified_ns: state.clock_seconds + 1,
            extra: JsonObject::new(),
        };
        install_file_entry(
            &mut state.fixture,
            workspace_id,
            entry.clone(),
            Some(request.content.as_bytes().to_vec()),
        );
        state.fixture.file_contents.insert(
            (workspace_id.clone(), request.path.clone()),
            FileContents {
                path: request.path.clone(),
                content: request.content.clone(),
                extra: JsonObject::new(),
            },
        );
        Ok(entry)
    }

    async fn delete_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<DeleteFileReceipt, ApiError> {
        self.record(
            "delete_file",
            workspace_id.to_string(),
            &serde_json::json!({ "path": path }),
            None,
        )?;
        if let Some(receipt) = self.take_scripted::<DeleteFileReceipt>("delete_file")? {
            if receipt.deleted {
                remove_file(&mut self.state()?.fixture, workspace_id, &receipt.path);
            }
            return Ok(receipt);
        }
        validate_mock_path(path)?;
        let mut state = self.state()?;
        require_active_workspace(&state.fixture, workspace_id)?;
        let deleted = remove_file(&mut state.fixture, workspace_id, path);
        Ok(DeleteFileReceipt {
            path: path.to_owned(),
            deleted,
            extra: JsonObject::new(),
        })
    }

    async fn upload_file(
        &self,
        workspace_id: &WorkspaceId,
        filename: &str,
        target_dir: &str,
        overwrite: bool,
        media_type: &str,
        content: Vec<u8>,
    ) -> Result<FileEntry, ApiError> {
        self.record(
            "upload_file",
            workspace_id.to_string(),
            &serde_json::json!({
                "filename": filename,
                "target_dir": target_dir,
                "overwrite": overwrite,
                "media_type": media_type,
                "content_length": content.len(),
            }),
            None,
        )?;
        if let Some(entry) = self.take_scripted::<FileEntry>("upload_file")? {
            install_file_entry(
                &mut self.state()?.fixture,
                workspace_id,
                entry.clone(),
                Some(content),
            );
            return Ok(entry);
        }
        let path = join_mock_path(target_dir, filename)?;
        let mut state = self.state()?;
        require_active_workspace(&state.fixture, workspace_id)?;
        let exists = state
            .fixture
            .binary_files
            .contains_key(&(workspace_id.clone(), path.clone()));
        if exists && !overwrite {
            return Err(ApiError::Protocol(format!(
                "mock file {path:?} already exists and overwrite is false"
            )));
        }
        let entry = FileEntry {
            path: path.clone(),
            kind: "file".to_owned(),
            size_bytes: content.len() as u64,
            modified_ns: state.clock_seconds + 1,
            extra: BTreeMap::from([(
                "media_type".to_owned(),
                Value::String(media_type.to_owned()),
            )]),
        };
        install_file_entry(
            &mut state.fixture,
            workspace_id,
            entry.clone(),
            Some(content.clone()),
        );
        if let Ok(text) = String::from_utf8(content) {
            state.fixture.file_contents.insert(
                (workspace_id.clone(), path.clone()),
                FileContents {
                    path,
                    content: text,
                    extra: JsonObject::new(),
                },
            );
        }
        Ok(entry)
    }

    async fn download_file(
        &self,
        workspace_id: &WorkspaceId,
        path: &str,
    ) -> Result<Vec<u8>, ApiError> {
        validate_mock_path(path)?;
        let state = self.state()?;
        state
            .fixture
            .binary_files
            .get(&(workspace_id.clone(), path.to_owned()))
            .cloned()
            .or_else(|| {
                state
                    .fixture
                    .file_contents
                    .get(&(workspace_id.clone(), path.to_owned()))
                    .map(|contents| contents.content.as_bytes().to_vec())
            })
            .ok_or_else(|| not_found("file", path))
    }

    async fn download_workspace_archive(
        &self,
        workspace_id: &WorkspaceId,
    ) -> Result<Vec<u8>, ApiError> {
        let mut state = self.state()?;
        if let Some(bytes) = state.fixture.workspace_archives.get(workspace_id).cloned() {
            return Ok(bytes);
        }
        let workspace = state
            .fixture
            .workspaces
            .iter()
            .find(|workspace| &workspace.id == workspace_id)
            .cloned()
            .ok_or_else(|| not_found("workspace", workspace_id.as_str()))?;
        let bytes = format!("mock archive for {}\n", workspace.name).into_bytes();
        state
            .fixture
            .workspace_archives
            .insert(workspace_id.clone(), bytes.clone());
        Ok(bytes)
    }
}
