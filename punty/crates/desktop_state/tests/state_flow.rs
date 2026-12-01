use std::sync::atomic::{AtomicUsize, Ordering};

use desktop_api::*;
use desktop_state::*;
use serde_json::json;

fn event(sequence: u64, kind: &str, payload: serde_json::Value) -> EventEnvelope {
    let task_id = payload
        .get("id")
        .and_then(serde_json::Value::as_str)
        .filter(|_| kind.starts_with("task."));
    serde_json::from_value(json!({
        "event_id": format!("evt_{sequence:026}"),
        "event_kind": kind,
        "event_version": 1,
        "sequence": sequence,
        "global_sequence": sequence,
        "occurred_at": format!("2026-08-10T12:00:{sequence:02}Z"),
        "workspace_id": "ws_00000000000000000000000001",
        "run_id": "run_00000000000000000000000001",
        "turn_id": null,
        "task_id": task_id,
        "agent_instance_id": null,
        "aggregate": {"type": kind.split('.').next().unwrap_or("unknown"), "id": task_id.unwrap_or("run_00000000000000000000000001")},
        "actor": {"type": "system", "id": "fixture"},
        "correlation_id": "corr_fixture",
        "causation_id": null,
        "payload": payload,
        "metadata": {},
        "previous_hash": null,
        "event_hash": format!("hash-{sequence}")
    }))
    .expect("event fixture")
}

fn task_payload() -> serde_json::Value {
    json!({
        "id": "task_00000000000000000000000001",
        "run_id": "run_00000000000000000000000001",
        "title": "Audit contracts",
        "description": "Keep the desktop honest",
        "state": "queued",
        "assignee_agent_instance_id": null,
        "ordinal": 1,
        "version": 1,
        "created_at": "2026-08-10T12:00:01Z",
        "updated_at": "2026-08-10T12:00:01Z"
    })
}

fn workspace() -> Workspace {
    serde_json::from_value(json!({
        "id": "ws_00000000000000000000000001",
        "name": "Desktop",
        "root_path": "/tmp/desktop",
        "state": "active",
        "version": 1,
        "created_at": "2026-08-10T12:00:00Z",
        "updated_at": "2026-08-10T12:00:00Z"
    }))
    .expect("workspace")
}

fn run() -> Run {
    serde_json::from_value(json!({
        "id": "run_00000000000000000000000001",
        "workspace_id": "ws_00000000000000000000000001",
        "title": "Native desktop",
        "state": "running",
        "root_agent": "root-architect",
        "root_agent_definition_id": null,
        "model_profile": "logical/general",
        "model_selection": null,
        "budget_usd": 5.0,
        "spent_usd": 0.0,
        "version": 1,
        "created_at": "2026-08-10T12:00:00Z",
        "updated_at": "2026-08-10T12:00:00Z"
    }))
    .expect("run")
}

fn agent(id: &str, parent: Option<&str>) -> AgentInstance {
    serde_json::from_value(json!({
        "id": id,
        "run_id": "run_00000000000000000000000001",
        "definition_id": "agentdef_00000000000000000000000001",
        "name": id,
        "title": id,
        "state": "running",
        "parent_agent_instance_id": parent,
        "model_profile": "logical/general",
        "workspace_path": null,
        "version": 1,
        "created_at": "2026-08-10T12:00:00Z",
        "updated_at": "2026-08-10T12:00:00Z"
    }))
    .expect("agent")
}

fn team() -> TeamInstance {
    serde_json::from_value(json!({
        "id": "teaminst_00000000000000000000000001",
        "run_id": "run_00000000000000000000000001",
        "topology": "supervisor",
        "state": "running",
        "root_agent_instance_id": "agentinst_00000000000000000000000001",
        "member_ids": [
            "agentinst_00000000000000000000000001",
            "agentinst_00000000000000000000000002"
        ],
        "definition": {},
        "created_at": "2026-08-10T12:00:00Z",
        "updated_at": "2026-08-10T12:00:00Z"
    }))
    .expect("team")
}

fn agent_definition() -> AgentDefinition {
    serde_json::from_value(json!({
        "id": "agentdef_00000000000000000000000001",
        "schema_version": 1,
        "version": "1.0.0",
        "name": "researcher",
        "title": "Researcher",
        "description": "Finds evidence",
        "source": "operator",
        "status": "active",
        "instructions": {"system": "Research carefully."},
        "model_policy": {"profile": "logical/general", "model_selection": null},
        "capabilities": {
            "tools": ["web.search"],
            "maximum_side_effect": "read",
            "connection_ids": [],
            "mcp_servers": [],
            "api_scopes": []
        }
    }))
    .expect("agent definition")
}

#[test]
fn event_log_deduplicates_detects_gaps_and_preserves_unknowns() {
    let run_id = RunId::from("run_00000000000000000000000001");
    let mut log = RunEventLog::new(run_id);
    let unknown = event(1, "future.unknown", json!({"opaque": [1, 2, 3]}));
    assert_eq!(
        log.ingest(unknown.clone()).expect("ingest"),
        IngestOutcome::Applied
    );
    assert_eq!(
        log.ingest(unknown).expect("dedupe"),
        IngestOutcome::Duplicate
    );
    let mut conflicting = event(1, "future.conflicting_event", json!({}));
    conflicting.event_id = EventId::from("evt_conflicting_sequence");
    assert!(matches!(
        log.ingest(conflicting),
        Err(EventLogError::SequenceConflict { sequence: 1, .. })
    ));
    assert_eq!(
        log.ingest(event(3, "run.completed", json!({})))
            .expect("gap outcome"),
        IngestOutcome::Gap(StoreEventGap {
            expected_sequence: 2,
            received_sequence: 3,
        })
    );
    assert_eq!(log.cursor(), 1);
    assert_eq!(log.events()[0].event_kind.as_str(), "future.unknown");
    assert_eq!(log.events()[0].payload["opaque"], json!([1, 2, 3]));
}

#[test]
fn immutable_snapshot_selectors_and_topology_are_framework_neutral() {
    let store = DesktopStore::default();
    let workspace = workspace();
    let run = run();
    let root = agent("agentinst_00000000000000000000000001", None);
    let child = agent(
        "agentinst_00000000000000000000000002",
        Some("agentinst_00000000000000000000000001"),
    );
    store
        .apply(StateUpdate::WorkspacesLoaded(vec![workspace.clone()]))
        .expect("workspaces");
    store
        .apply(StateUpdate::RunsLoaded {
            workspace_id: workspace.id.clone(),
            values: vec![run.clone()],
        })
        .expect("runs");
    store
        .apply(StateUpdate::AgentsLoaded {
            run_id: run.id.clone(),
            values: vec![root.clone(), child.clone()],
        })
        .expect("agents");
    store
        .apply(StateUpdate::AgentDefinitionsLoaded(
            vec![agent_definition()],
        ))
        .expect("agent definitions");
    store
        .apply(StateUpdate::TeamsLoaded {
            run_id: run.id.clone(),
            values: vec![team()],
        })
        .expect("teams");
    store
        .apply(StateUpdate::FilesLoaded {
            workspace_id: workspace.id.clone(),
            values: vec![FileEntry {
                path: "src/main.rs".to_owned(),
                kind: "file".to_owned(),
                size_bytes: 42,
                modified_ns: 1,
                extra: JsonObject::new(),
            }],
        })
        .expect("files");
    store
        .apply_local_action(&DesktopAction::SelectWorkspace {
            workspace_id: workspace.id.clone(),
        })
        .expect("select workspace");
    store
        .apply_local_action(&DesktopAction::SelectRun {
            run_id: run.id.clone(),
        })
        .expect("select run");
    store
        .apply_local_action(&DesktopAction::SelectAgent {
            run_id: run.id.clone(),
            agent_instance_id: child.id.clone(),
        })
        .expect("select agent");

    let snapshot = store.snapshot().expect("snapshot");
    assert_eq!(
        snapshot.selected_workspace().map(|item| &item.id),
        Some(&workspace.id)
    );
    assert_eq!(
        snapshot.selected_agent().map(|item| &item.id),
        Some(&child.id)
    );
    assert_eq!(snapshot.agent_definitions()[0].name, "researcher");
    assert_eq!(
        snapshot.files_for_selected_workspace()[0].path,
        "src/main.rs"
    );
    let topology = snapshot.topology_for_selected_run();
    assert_eq!(topology.agents.len(), 2);
    assert!(
        topology
            .edges
            .iter()
            .any(|edge| edge.kind == TopologyEdgeKind::Parent)
    );
    assert!(
        topology
            .edges
            .iter()
            .any(|edge| edge.kind == TopologyEdgeKind::TeamMembership)
    );
}

#[test]
fn workspace_git_reads_are_keyed_by_backend_response_and_selected_query() {
    let store = DesktopStore::default();
    let workspace = workspace();
    store
        .apply(StateUpdate::WorkspacesLoaded(vec![workspace.clone()]))
        .expect("workspaces");
    store
        .apply_local_action(&DesktopAction::SelectWorkspace {
            workspace_id: workspace.id.clone(),
        })
        .expect("select workspace");

    let staged_query = WorkspaceGitDiffQuery {
        staged: true,
        path: Some("src/main.rs".to_owned()),
        context_lines: 5,
    };
    assert_eq!(
        store
            .apply_local_action(&DesktopAction::LoadWorkspaceGit {
                workspace_id: workspace.id.clone(),
                diff_query: staged_query.clone(),
            })
            .expect("select Git projection"),
        ApplyOutcome::Updated
    );

    let status: WorkspaceGitStatus = serde_json::from_value(json!({
        "workspace_id": workspace.id,
        "workspace_state": "archived",
        "repository": true,
        "clean": false,
        "branch": {
            "head": "feature/desktop",
            "oid": "0123456789abcdef",
            "upstream": null,
            "ahead": 0,
            "behind": 0,
            "detached": false,
            "unborn": false
        },
        "entries": [{
            "path": "src/main.rs",
            "original_path": null,
            "kind": "ordinary",
            "index_status": "M",
            "worktree_status": ".",
            "submodule": "N...",
            "rename_score": null
        }],
        "truncated": false
    }))
    .expect("status");
    let diff = WorkspaceGitDiff {
        workspace_id: workspace.id.clone(),
        workspace_state: WorkspaceState::from("archived"),
        repository: true,
        diff: "diff --git a/src/main.rs b/src/main.rs\n".to_owned(),
        staged: staged_query.staged,
        path: staged_query.path.clone(),
        context_lines: staged_query.context_lines,
        truncated: false,
        output_bytes: 40,
        extra: JsonObject::new(),
    };
    store
        .apply(StateUpdate::WorkspaceGitStatusLoaded(status.clone()))
        .expect("Git status");
    store
        .apply(StateUpdate::WorkspaceGitDiffLoaded(diff.clone()))
        .expect("Git diff");

    let snapshot = store.snapshot().expect("snapshot");
    assert_eq!(
        snapshot.git_diff_query_for_workspace(&workspace.id),
        staged_query
    );
    assert_eq!(snapshot.git_status_for_selected_workspace(), Some(&status));
    assert_eq!(snapshot.git_diff_for_selected_workspace(), Some(&diff));
    assert_eq!(
        snapshot.git_diff_for_workspace(&workspace.id, &staged_query),
        Some(&diff)
    );

    let non_repository = WorkspaceGitStatus {
        workspace_id: workspace.id.clone(),
        workspace_state: WorkspaceState::from("archived"),
        repository: false,
        clean: true,
        branch: None,
        entries: Vec::new(),
        truncated: false,
        extra: JsonObject::new(),
    };
    store
        .apply(StateUpdate::WorkspaceGitStatusLoaded(
            non_repository.clone(),
        ))
        .expect("non-repository status");
    assert_eq!(
        store
            .snapshot()
            .expect("snapshot")
            .git_status_for_selected_workspace(),
        Some(&non_repository)
    );
}

#[test]
fn turn_preferences_are_shared_per_run_and_nullable_controls_return_to_auto() {
    let store = DesktopStore::default();
    let run_id = RunId::from("run_00000000000000000000000001");
    assert_eq!(
        store
            .snapshot()
            .expect("snapshot")
            .inference_preferences_for_run(&run_id),
        InferencePreferences::default()
    );

    assert_eq!(
        store
            .apply_local_action(&DesktopAction::UpdateTurnPreferences {
                run_id: run_id.clone(),
                mode: Some(InteractionMode::Review),
                model_profile_override: Some(Some("logical/reasoning-large".to_owned())),
                reasoning_effort: Some(Some(ReasoningEffort::High)),
            })
            .expect("local preference update"),
        ApplyOutcome::Updated
    );
    let preferences = store
        .snapshot()
        .expect("snapshot")
        .inference_preferences_for_run(&run_id);
    assert_eq!(preferences.mode, InteractionMode::Review);
    assert_eq!(
        preferences.model_profile_override.as_deref(),
        Some("logical/reasoning-large")
    );
    assert_eq!(preferences.reasoning_effort, Some(ReasoningEffort::High));

    store
        .apply_local_action(&DesktopAction::UpdateTurnPreferences {
            run_id: run_id.clone(),
            mode: None,
            model_profile_override: Some(None),
            reasoning_effort: Some(None),
        })
        .expect("return nullable controls to auto");
    let preferences = store
        .snapshot()
        .expect("snapshot")
        .inference_preferences_for_run(&run_id);
    assert_eq!(preferences.mode, InteractionMode::Review);
    assert_eq!(preferences.model_profile_override, None);
    assert_eq!(preferences.reasoning_effort, None);
}

#[test]
fn canonical_reducer_keeps_raw_events_and_only_projects_complete_payloads() {
    let store = DesktopStore::default();
    let created = event(1, "task.created", task_payload());
    assert_eq!(
        store
            .apply(StateUpdate::CanonicalEvent(Box::new(created.clone())))
            .expect("created"),
        ApplyOutcome::Event(IngestOutcome::Applied)
    );
    assert_eq!(
        store
            .apply(StateUpdate::CanonicalEvent(Box::new(created)))
            .expect("duplicate"),
        ApplyOutcome::Event(IngestOutcome::Duplicate)
    );
    let unknown = event(2, "novel.signal", json!({"keep": "all"}));
    store
        .apply(StateUpdate::CanonicalEvent(Box::new(unknown)))
        .expect("unknown is retained");
    let removed = event(3, "task.removed", task_payload());
    store
        .apply(StateUpdate::CanonicalEvent(Box::new(removed)))
        .expect("removed");
    let snapshot = store.snapshot().expect("snapshot");
    assert!(snapshot.tasks.is_empty());
    let transcript = snapshot
        .transcripts
        .get(&RunId::from("run_00000000000000000000000001"))
        .expect("transcript");
    assert_eq!(transcript.len(), 3);
    assert_eq!(transcript[1].kind, TranscriptKind::Unknown);
    assert_eq!(transcript[1].event.payload["keep"], "all");
    assert!(matches!(
        snapshot.resource_state(ResourceClass::Tasks),
        Some(ResourceState::Stale { reason }) if reason.contains("task.removed")
    ));
    assert!(matches!(
        snapshot.resource_state(ResourceClass::EventChain),
        Some(ResourceState::Stale { reason }) if reason.contains("task.removed")
    ));
}

#[test]
fn pending_and_synchronous_failures_retain_renderable_operation_identity() {
    let store = DesktopStore::default();
    let id = ActionId::new("action-visible-failure");
    let task_id = TaskId::new("task_00000000000000000000000001");
    let action = DesktopAction::DeleteTask {
        task_id: task_id.clone(),
    };
    store
        .apply(StateUpdate::ActionPending {
            id: id.clone(),
            action: action.clone(),
        })
        .expect("pending");
    store
        .apply(StateUpdate::ActionFailed {
            id: id.clone(),
            reason: "policy denied deletion".into(),
        })
        .expect("failure");
    store
        .apply(StateUpdate::DispatchFailed {
            operation: action.operation_identity(),
            reason: "dispatcher is unavailable".into(),
        })
        .expect("dispatch failure");

    let model = store.snapshot().expect("snapshot");
    let pending = model.pending_actions.get(&id).expect("pending retained");
    assert_eq!(pending.operation.kind, OperationKind::DeleteTask);
    assert_eq!(pending.operation.label(), "Delete task");
    assert_eq!(pending.operation.target.as_deref(), Some(task_id.as_str()));
    assert_eq!(pending.failure_reason(), Some("policy denied deletion"));
    assert!(matches!(
        model.resource_state(ResourceClass::Tasks),
        Some(ResourceState::Failed { reason }) if reason == "policy denied deletion"
    ));
    let dispatch = model
        .latest_dispatch_failure
        .as_ref()
        .expect("dispatch failure visible");
    assert_eq!(dispatch.operation.kind, OperationKind::DeleteTask);
    assert_eq!(dispatch.reason, "dispatcher is unavailable");
}

#[test]
fn existing_contract_updates_project_authoritative_resources_and_transfer_receipts() {
    let store = DesktopStore::default();
    let workspace_id = WorkspaceId::new("ws_contract_completion");
    let run_id = RunId::new("run_contract_completion");
    let artifact_id = ArtifactId::new("artifact_contract_completion");
    let mut updated_workspace = workspace();
    updated_workspace.id = workspace_id.clone();
    updated_workspace.name = "Renamed workspace".into();
    updated_workspace.state = WorkspaceState::new("archived");
    store
        .apply(StateUpdate::WorkspaceLoaded(updated_workspace.clone()))
        .expect("workspace update");
    store
        .apply(StateUpdate::EventChainStatusLoaded {
            run_id: run_id.clone(),
            value: EventChainStatus {
                valid: true,
                failed_event_id: None,
                latest_sequence: 42,
            },
        })
        .expect("event chain");
    store
        .apply(StateUpdate::ModelLoaded(ModelEntry {
            provider: "fixture".into(),
            model: "reasoner".into(),
            profiles: vec!["logical/general".into()],
            capabilities: vec!["text".into()],
            context_tokens: 128_000,
            local: true,
            enabled: true,
            healthy: true,
            priority: 1,
            cost_input_per_million: 0.0,
            cost_output_per_million: 0.0,
            metadata: JsonObject::new(),
            extra: JsonObject::new(),
        }))
        .expect("model update");
    store
        .apply(StateUpdate::FileEntryLoaded {
            workspace_id: workspace_id.clone(),
            value: FileEntry {
                path: "notes/result.md".into(),
                kind: "file".into(),
                size_bytes: 11,
                modified_ns: 7,
                extra: JsonObject::new(),
            },
        })
        .expect("file update");
    store
        .apply(StateUpdate::ArtifactLoaded(Artifact {
            id: artifact_id.clone(),
            workspace_id: workspace_id.clone(),
            run_id: Some(run_id.clone()),
            name: "result.md".into(),
            media_type: "text/markdown".into(),
            sha256: "fixture".into(),
            size_bytes: 11,
            metadata: JsonObject::new(),
            created_at: "2026-08-10T12:00:00Z".into(),
            extra: JsonObject::new(),
        }))
        .expect("artifact update");
    store
        .apply(StateUpdate::TransferCompleted(TransferRecord {
            kind: TransferKind::ArtifactDownload,
            remote_target: artifact_id.to_string(),
            local_path: "/tmp/result.md".into(),
            bytes: 11,
        }))
        .expect("transfer receipt");

    let model = store.snapshot().expect("snapshot");
    assert_eq!(
        model.workspaces.get(&workspace_id),
        Some(&updated_workspace)
    );
    assert_eq!(
        model
            .event_chain_statuses
            .get(&run_id)
            .map(|value| value.latest_sequence),
        Some(42)
    );
    assert_eq!(model.models[0].selection(), "fixture:reasoner");
    assert_eq!(
        model.workspace_files[&workspace_id][0].path,
        "notes/result.md"
    );
    assert!(model.artifacts.contains_key(&artifact_id));
    assert_eq!(
        model.last_transfer.as_ref().map(|value| value.kind),
        Some(TransferKind::ArtifactDownload)
    );
    for class in [
        ResourceClass::Workspaces,
        ResourceClass::EventChain,
        ResourceClass::Models,
        ResourceClass::Files,
        ResourceClass::Artifacts,
        ResourceClass::Transfers,
    ] {
        assert_eq!(model.resource_state(class), Some(&ResourceState::Ready));
    }
}

#[test]
fn transfer_operation_identity_never_exposes_the_local_source_path() {
    let action = DesktopAction::UploadFile {
        workspace_id: WorkspaceId::new("ws_transfer"),
        request: FileUploadRequest {
            source_path: "/operator/private/source.txt".into(),
            filename: "source.txt".into(),
            target_dir: "uploads".into(),
            overwrite: false,
            media_type: "text/plain".into(),
        },
    };
    let identity = action.operation_identity();
    assert_eq!(identity.kind, OperationKind::UploadFile);
    assert_eq!(identity.target.as_deref(), Some("source.txt"));
    assert_ne!(
        identity.target.as_deref(),
        Some("/operator/private/source.txt")
    );
    assert_eq!(
        identity.kind.resource_class(),
        Some(ResourceClass::Transfers)
    );
}

#[test]
fn loaded_projection_clears_its_stale_resource_state() {
    let store = DesktopStore::default();
    store
        .apply(StateUpdate::CanonicalEvent(Box::new(event(
            1,
            "task.created",
            task_payload(),
        ))))
        .expect("canonical event");
    assert!(matches!(
        store
            .snapshot()
            .expect("snapshot")
            .resource_state(ResourceClass::Tasks),
        Some(ResourceState::Stale { .. })
    ));
    store
        .apply(StateUpdate::TasksLoaded {
            run_id: RunId::new("run_00000000000000000000000001"),
            values: Vec::new(),
        })
        .expect("reconciled tasks");
    assert_eq!(
        store
            .snapshot()
            .expect("snapshot")
            .resource_state(ResourceClass::Tasks),
        Some(&ResourceState::Ready)
    );
}

#[test]
fn model_request_lifecycle_invalidates_the_backend_lease_projection() {
    let impacted = ResourceClass::impacted_by_event("model.request_started");
    assert!(impacted.contains(&ResourceClass::ModelLeases));
    assert!(impacted.contains(&ResourceClass::EventChain));
    assert!(!impacted.contains(&ResourceClass::Models));
}

#[test]
fn local_preferences_default_to_the_authoritative_light_theme() {
    assert_eq!(LocalPreferences::default().theme_id, "red-pencil-light");
}

#[tokio::test]
async fn snapshot_pages_to_empty_and_stream_tracks_heartbeats_duplicates_and_cursor() {
    let run_id = RunId::from("run_00000000000000000000000001");
    let events: Vec<_> = (1..=5)
        .map(|sequence| event(sequence, "model.request_started", json!({})))
        .collect();
    let mut fixture = MockFixture::minimal();
    fixture.snapshot_page_size = 2;
    fixture.events.insert(run_id.clone(), events.clone());
    let api = MockPuntyApi::new(fixture);
    let batch = SnapshotPager::default()
        .load_missing(&api, &run_id, 0)
        .await
        .expect("snapshot pages");
    assert_eq!(batch.events.len(), 5);
    assert_eq!(batch.pages, 4);
    assert_eq!(batch.last_sequence, 5);

    api.set_stream_script(
        run_id.clone(),
        vec![
            Ok(EventStreamMessage::Heartbeat {
                comment: "heartbeat".to_owned(),
            }),
            Ok(EventStreamMessage::Event(Box::new(events[0].clone()))),
            Ok(EventStreamMessage::Event(Box::new(events[0].clone()))),
            Ok(EventStreamMessage::Event(Box::new(events[1].clone()))),
        ],
    )
    .expect("stream script");
    let mut accepted = Vec::new();
    let report = consume_stream_once(&api, &run_id, 0, |message| {
        accepted.push(message);
        Ok(())
    })
    .await
    .expect("stream consumed");
    assert_eq!(report.events, 2);
    assert_eq!(report.duplicates, 1);
    assert_eq!(report.heartbeats, 1);
    assert_eq!(report.last_sequence, 2);
    assert_eq!(accepted.len(), 3);
}

#[tokio::test]
async fn stream_gap_fails_before_out_of_order_event_reaches_reducer() {
    let run_id = RunId::from("run_00000000000000000000000001");
    let api = MockPuntyApi::new(MockFixture::minimal());
    api.set_stream_script(
        run_id.clone(),
        vec![Ok(EventStreamMessage::Event(Box::new(event(
            2,
            "run.completed",
            json!({}),
        ))))],
    )
    .expect("stream script");
    let mut accepted = 0;
    let error = consume_stream_once(&api, &run_id, 0, |_| {
        accepted += 1;
        Ok(())
    })
    .await
    .expect_err("gap must fail");
    assert_eq!(
        error,
        SyncError::Gap(SyncEventGap {
            expected_sequence: 1,
            received_sequence: 2,
        })
    );
    assert_eq!(accepted, 0);
}

#[test]
fn dispatcher_is_replaceable_without_importing_a_shell() {
    struct RecordingDispatcher(AtomicUsize);
    impl ActionDispatcher for RecordingDispatcher {
        fn dispatch(&self, _action: DesktopAction) -> Result<ActionId, DispatchError> {
            let id = self.0.fetch_add(1, Ordering::SeqCst) + 1;
            Ok(ActionId::new(format!("action_{id}")))
        }
    }
    let dispatcher = RecordingDispatcher(AtomicUsize::new(0));
    let id = dispatcher
        .dispatch(DesktopAction::SwitchConfigPage {
            page_id: ConfigPageId::from("cron"),
        })
        .expect("dispatch");
    assert_eq!(id, ActionId::new("action_1"));
}
