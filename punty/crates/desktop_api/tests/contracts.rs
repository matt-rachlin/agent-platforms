use desktop_api::*;
use futures::StreamExt;
use serde_json::json;

fn envelope(sequence: u64, kind: &str) -> EventEnvelope {
    serde_json::from_value(json!({
        "event_id": format!("evt_{sequence:026}"),
        "event_kind": kind,
        "event_version": 1,
        "sequence": sequence,
        "global_sequence": sequence + 100,
        "occurred_at": "2026-08-10T12:00:00Z",
        "workspace_id": "ws_00000000000000000000000001",
        "run_id": "run_00000000000000000000000001",
        "turn_id": null,
        "task_id": null,
        "agent_instance_id": null,
        "aggregate": {"type": "run", "id": "run_00000000000000000000000001"},
        "actor": {"type": "system", "id": "test"},
        "correlation_id": "corr_test",
        "causation_id": null,
        "payload": {"future_payload": true},
        "metadata": {},
        "previous_hash": null,
        "event_hash": format!("hash-{sequence}"),
        "future_envelope_field": {"kept": true}
    }))
    .expect("valid event fixture")
}

#[test]
fn live_wire_shapes_keep_additive_fields_and_numeric_capabilities() {
    let capabilities: Capabilities = serde_json::from_value(json!({
        "mode": "production",
        "runtime": "langgraph",
        "features": {
            "sse": true,
            "registered_tool_count": 188,
            "future_capability": {"state": "preview"}
        },
        "contract_revision": 2
    }))
    .expect("mixed capability values are supported");
    assert_eq!(capabilities.enabled("sse"), Some(true));
    assert_eq!(capabilities.count("registered_tool_count"), Some(188));
    assert!(capabilities.extra.contains_key("contract_revision"));

    let event = envelope(1, "future.domain_event");
    assert_eq!(event.event_kind.as_str(), "future.domain_event");
    assert_eq!(event.global_sequence, 101);
    assert!(event.extra.contains_key("future_envelope_field"));
    assert!(event.payload.contains_key("future_payload"));
}

#[test]
fn nullable_patch_fields_distinguish_clear_from_no_change() {
    let clear_assignee = UpdateTask {
        assignee_agent_instance_id: Some(None),
        ..UpdateTask::default()
    };
    assert_eq!(
        serde_json::to_value(clear_assignee).expect("serialize"),
        json!({"assignee_agent_instance_id": null})
    );
    let clear_model = UpdateSchedule {
        model_selection: Some(None),
        ..UpdateSchedule::default()
    };
    assert_eq!(
        serde_json::to_value(clear_model).expect("serialize"),
        json!({"model_selection": null})
    );
}

#[test]
fn workspace_git_wire_contract_is_typed_bounded_and_forward_compatible() {
    let status: WorkspaceGitStatus = serde_json::from_value(json!({
        "workspace_id": "ws_00000000000000000000000001",
        "workspace_state": "archived",
        "repository": true,
        "clean": false,
        "branch": {
            "head": "feature/desktop",
            "oid": "0123456789abcdef",
            "upstream": "origin/feature/desktop",
            "ahead": 2,
            "behind": 1,
            "detached": false,
            "unborn": false,
            "future_branch_field": "retained"
        },
        "entries": [{
            "path": "src/main.rs",
            "original_path": null,
            "kind": "future_status_kind",
            "index_status": ".",
            "worktree_status": "M",
            "submodule": "N...",
            "rename_score": null,
            "future_entry_field": 1
        }],
        "truncated": false,
        "future_status_field": {"retained": true}
    }))
    .expect("Git status response");
    assert_eq!(status.workspace_state.as_str(), "archived");
    assert_eq!(status.entries[0].kind.as_str(), "future_status_kind");
    assert!(status.entries[0].extra.contains_key("future_entry_field"));
    assert!(status.extra.contains_key("future_status_field"));

    let query: WorkspaceGitDiffQuery = serde_json::from_value(json!({})).expect("query defaults");
    assert_eq!(query, WorkspaceGitDiffQuery::default());
    assert_eq!(query.context_lines, 3);
    assert!(
        WorkspaceGitDiffQuery {
            context_lines: 21,
            ..WorkspaceGitDiffQuery::default()
        }
        .validate()
        .is_err()
    );

    let diff: WorkspaceGitDiff = serde_json::from_value(json!({
        "workspace_id": "ws_00000000000000000000000001",
        "workspace_state": "active",
        "repository": true,
        "diff": "diff --git a/src/main.rs b/src/main.rs\n",
        "staged": true,
        "path": "src/main.rs",
        "context_lines": 7,
        "truncated": true,
        "output_bytes": 2000000,
        "future_diff_field": "retained"
    }))
    .expect("Git diff response");
    assert_eq!(diff.query().context_lines, 7);
    assert!(diff.extra.contains_key("future_diff_field"));
}

#[tokio::test]
async fn deterministic_mock_serves_exact_workspace_git_queries() {
    let workspace_id = WorkspaceId::from("ws_00000000000000000000000001");
    let query = WorkspaceGitDiffQuery {
        staged: true,
        path: Some("src/main.rs".to_owned()),
        context_lines: 5,
    };
    let status = WorkspaceGitStatus {
        workspace_id: workspace_id.clone(),
        workspace_state: WorkspaceState::from("archived"),
        repository: true,
        clean: false,
        branch: None,
        entries: Vec::new(),
        truncated: false,
        extra: JsonObject::new(),
    };
    let diff = WorkspaceGitDiff {
        workspace_id: workspace_id.clone(),
        workspace_state: WorkspaceState::from("archived"),
        repository: true,
        diff: "bounded diff".to_owned(),
        staged: query.staged,
        path: query.path.clone(),
        context_lines: query.context_lines,
        truncated: false,
        output_bytes: 12,
        extra: JsonObject::new(),
    };
    let mut fixture = MockFixture::minimal();
    fixture
        .workspace_git_statuses
        .insert(workspace_id.clone(), status.clone());
    fixture
        .workspace_git_diffs
        .insert((workspace_id.clone(), query.clone()), diff.clone());
    let api = MockPuntyApi::new(fixture);

    assert_eq!(
        api.workspace_git_status(&workspace_id)
            .await
            .expect("status fixture"),
        status
    );
    assert_eq!(
        api.workspace_git_diff(&workspace_id, &query)
            .await
            .expect("diff fixture"),
        diff
    );
    assert!(
        api.workspace_git_diff(&workspace_id, &WorkspaceGitDiffQuery::default())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn deterministic_mock_preserves_scripted_responses_errors_and_command_logging() {
    let api = MockPuntyApi::new(MockFixture::minimal());
    let receipt = CommandReceipt {
        accepted: true,
        run_id: RunId::from("run_00000000000000000000000001"),
        queued_at: "queue_00000000000000000000000001".to_owned(),
        extra: JsonObject::new(),
    };
    api.push_response("send_message", Ok(&receipt))
        .expect("script response");
    let request = SendMessage {
        idempotency_key: "desktop-command-0001".to_owned(),
        content: "hello".to_owned(),
        mode: InteractionMode::Discuss,
        addressed_agent_id: None,
        model_profile_override: None,
        reasoning_effort: Some(ReasoningEffort::High),
    };
    let returned = api
        .send_message(&receipt.run_id, &request)
        .await
        .expect("scripted command succeeds");
    assert_eq!(returned, receipt);
    let commands = api.commands().expect("command log");
    assert_eq!(commands.len(), 1);
    assert_eq!(commands[0].operation, "send_message");
    assert_eq!(
        commands[0].idempotency_key.as_deref(),
        Some("desktop-command-0001")
    );
    assert!(commands[0].body.get("idempotency_key").is_none());
    assert_eq!(commands[0].body["reasoning_effort"], "high");

    let denied = ApiError::Protocol("scripted cancellation denial".to_owned());
    api.push_response::<Run>("cancel_run", Err(denied.clone()))
        .expect("script error");
    assert_eq!(api.cancel_run(&receipt.run_id).await, Err(denied));
    assert_eq!(api.commands().expect("command log").len(), 2);
}

#[tokio::test]
async fn stateful_mock_round_trips_workspace_run_messages_tasks_and_events() {
    let api = MockPuntyApi::new(MockFixture::minimal());
    let workspace = api
        .create_workspace(&CreateWorkspace {
            name: "Round-trip workspace".to_owned(),
            root_path: None,
        })
        .await
        .expect("create workspace");
    assert_eq!(
        api.list_workspaces().await.expect("workspaces"),
        vec![workspace.clone()]
    );
    assert!(
        !api.workspace_git_status(&workspace.id)
            .await
            .expect("default Git status")
            .repository
    );
    let updated_workspace = api
        .update_workspace(
            &workspace.id,
            &UpdateWorkspace {
                name: Some("Renamed workspace".to_owned()),
                state: None,
            },
        )
        .await
        .expect("update workspace");
    assert_eq!(updated_workspace.version, 2);

    let create_run = CreateRun {
        title: "Exercise the mock authority".to_owned(),
        initial_message: Some("Start the deterministic turn".to_owned()),
        root_agent: "root-agent".to_owned(),
        root_agent_definition_id: None,
        model_profile: "logical/reasoning-large".to_owned(),
        budget_usd: 10.0,
    };
    let run = api
        .create_run(&workspace.id, &create_run, Some("run-create-key"))
        .await
        .expect("create run");
    assert_eq!(
        api.create_run(&workspace.id, &create_run, Some("run-create-key"))
            .await
            .expect("idempotent run replay"),
        run
    );
    assert_eq!(api.list_agents(&run.id).await.expect("agents").len(), 1);
    let initial_event_count = api
        .event_snapshot(&run.id, 0)
        .await
        .expect("initial events")
        .len();
    assert!(initial_event_count >= 7);

    let message = SendMessage {
        idempotency_key: "message-key".to_owned(),
        content: "Confirm this workflow".to_owned(),
        mode: InteractionMode::Review,
        addressed_agent_id: None,
        model_profile_override: None,
        reasoning_effort: Some(ReasoningEffort::Medium),
    };
    let receipt = api
        .send_message(&run.id, &message)
        .await
        .expect("send message");
    let after_message = api
        .event_snapshot(&run.id, 0)
        .await
        .expect("message events");
    assert!(after_message.len() > initial_event_count);
    assert!(after_message.iter().any(|event| {
        event.event_kind.as_str() == "agent.message_sent"
            && event
                .payload
                .get("content")
                .and_then(serde_json::Value::as_str)
                == Some("Mock agent acknowledged: Confirm this workflow")
    }));
    assert_eq!(
        api.send_message(&run.id, &message)
            .await
            .expect("idempotent message replay"),
        receipt
    );
    assert_eq!(
        api.event_snapshot(&run.id, 0)
            .await
            .expect("events after replay")
            .len(),
        after_message.len()
    );

    let routed = api
        .update_run_model(
            &run.id,
            &UpdateRunModel {
                model_profile: "logical/fast".to_owned(),
                model_selection: Some("mock:deterministic".to_owned()),
            },
        )
        .await
        .expect("update route");
    assert_eq!(routed.model_profile, "logical/fast");
    let task = api
        .create_task(
            &run.id,
            &CreateTask {
                title: "Verify lifecycle".to_owned(),
                description: "Create, update, and remove.".to_owned(),
                state: TaskState::new("queued"),
                assignee_agent_instance_id: None,
            },
        )
        .await
        .expect("create task");
    let completed = api
        .update_task(
            &task.id,
            &UpdateTask {
                state: Some(TaskState::new("completed")),
                ..UpdateTask::default()
            },
        )
        .await
        .expect("complete task");
    assert_eq!(completed.state.as_str(), "completed");
    assert_eq!(
        api.delete_task(&task.id).await.expect("delete task").id,
        task.id
    );
    assert!(
        api.list_tasks(&run.id)
            .await
            .expect("tasks after delete")
            .is_empty()
    );
    let cancelled = api.cancel_run(&run.id).await.expect("cancel run");
    assert_eq!(cancelled.state.as_str(), "cancelled");
    assert!(api.verify_event_chain(&run.id).await.expect("chain").valid);
}

#[tokio::test]
async fn operable_mock_round_trips_management_surfaces() {
    let api = MockPuntyApi::default();
    let workspace = api
        .list_workspaces()
        .await
        .expect("seed workspace")
        .into_iter()
        .next()
        .expect("operable fixture is populated");

    let pending = api
        .list_approvals(&ApprovalFilter {
            state: Some("pending".to_owned()),
            run_id: None,
        })
        .await
        .expect("pending approvals")
        .into_iter()
        .next()
        .expect("seed pending approval");
    let decided = api
        .decide_approval(
            &pending.id,
            &DecideApproval {
                decision: ApprovalChoice::Approve,
                comment: Some("verified".to_owned()),
                scope: ApprovalScope::Once,
            },
        )
        .await
        .expect("decide approval");
    assert_eq!(decided.state.as_str(), "approved");

    let mut definition = api
        .list_agent_definitions()
        .await
        .expect("definitions")
        .into_iter()
        .next()
        .expect("seed definition");
    definition.id = None;
    definition.version = None;
    definition.name = "release-reviewer".to_owned();
    definition.title = "Release Reviewer".to_owned();
    let created_definition = api
        .create_agent_definition(&definition)
        .await
        .expect("create definition");
    let definition_id = created_definition.id.clone().expect("assigned id");
    let mut replacement = created_definition.clone();
    replacement.description = "Updated deterministic reviewer".to_owned();
    let replaced = api
        .replace_agent_definition(&definition_id, &replacement)
        .await
        .expect("replace definition");
    assert_eq!(replaced.version.as_deref(), Some("2"));
    assert_eq!(
        api.retire_agent_definition(&definition_id)
            .await
            .expect("retire definition")
            .status,
        "retired"
    );

    let model = api
        .register_model(&RegisterModel {
            provider: "ollama".to_owned(),
            model: "mock-local".to_owned(),
            profiles: vec!["logical/local".to_owned()],
            capabilities: vec!["text".to_owned()],
            context_tokens: 16_384,
            priority: 10,
            cost_input_per_million: 0.0,
            cost_output_per_million: 0.0,
            metadata: JsonObject::new(),
        })
        .await
        .expect("register model");
    assert!(model.local);
    let model = api
        .update_model(
            &model.provider,
            &model.model,
            &UpdateModel {
                enabled: Some(false),
                priority: Some(20),
                ..UpdateModel::default()
            },
        )
        .await
        .expect("update model");
    assert!(!model.enabled);
    assert!(
        api.refresh_model(&model.provider, &model.model)
            .await
            .expect("refresh model")
            .healthy
    );
    assert!(
        api.remove_model(&model.provider, &model.model)
            .await
            .expect("remove model")
            .removed
    );

    let knowledge_base = api
        .create_knowledge_base(
            &workspace.id,
            &CreateKnowledgeBase {
                name: "Release notes".to_owned(),
                kind: "documents".to_owned(),
                source: "workspace://release".to_owned(),
                permissions: vec!["read".to_owned()],
                retrieval: JsonObject::new(),
                memory_write_mode: "disabled".to_owned(),
            },
        )
        .await
        .expect("create knowledge base");
    let knowledge_base = api
        .update_knowledge_base(
            &knowledge_base.id,
            &UpdateKnowledgeBase {
                attached: Some(true),
                reindex: true,
                ..UpdateKnowledgeBase::default()
            },
        )
        .await
        .expect("update knowledge base");
    assert!(knowledge_base.attached);

    let schedule = api
        .create_schedule(
            &workspace.id,
            &CreateSchedule {
                title: "Release check".to_owned(),
                prompt: "Review release readiness.".to_owned(),
                mode: InteractionMode::Review,
                agent_definition_id: definition_id,
                model_profile: "logical/reasoning-large".to_owned(),
                model_selection: Some("mock:deterministic".to_owned()),
                budget_usd: 1.0,
                enabled: true,
                schedule: ScheduleTiming::Interval {
                    every: 1,
                    unit: "hour".to_owned(),
                    start_at: None,
                },
            },
        )
        .await
        .expect("create schedule");
    let schedule = api
        .update_schedule(
            &schedule.id,
            &UpdateSchedule {
                model_selection: Some(None),
                title: Some("Updated release check".to_owned()),
                ..UpdateSchedule::default()
            },
        )
        .await
        .expect("update schedule");
    assert_eq!(schedule.model_selection, None);
    let scheduled_run = api
        .run_schedule_now(&schedule.id)
        .await
        .expect("run schedule now");
    assert_eq!(scheduled_run.workspace_id, workspace.id);
    assert!(
        !api.set_schedule_enabled(&schedule.id, false)
            .await
            .expect("pause schedule")
            .enabled
    );
    assert_eq!(
        api.archive_schedule(&schedule.id)
            .await
            .expect("archive schedule")
            .status
            .as_str(),
        "archived"
    );

    let tool = api
        .list_tools()
        .await
        .expect("tools")
        .into_iter()
        .next()
        .expect("seed tool");
    assert!(
        !api.update_tool(&tool.name, &UpdateTool { enabled: false })
            .await
            .expect("disable tool")
            .enabled
    );
}

#[tokio::test]
async fn operable_mock_round_trips_files_and_artifacts() {
    let api = MockPuntyApi::default();
    let workspace = api
        .list_workspaces()
        .await
        .expect("seed workspace")
        .remove(0);
    let run = api
        .list_runs(&workspace.id)
        .await
        .expect("seed run")
        .remove(0);

    let written = api
        .write_file(
            &workspace.id,
            &WriteFile {
                path: "notes/review.txt".to_owned(),
                content: "ready".to_owned(),
            },
        )
        .await
        .expect("write file");
    assert_eq!(written.size_bytes, 5);
    assert_eq!(
        api.read_file(&workspace.id, &written.path)
            .await
            .expect("read file")
            .content,
        "ready"
    );
    assert_eq!(
        api.download_file(&workspace.id, &written.path)
            .await
            .expect("download file"),
        b"ready"
    );
    assert!(
        api.list_files(&workspace.id, "")
            .await
            .expect("file listing")
            .iter()
            .any(|entry| entry.path == written.path)
    );
    let uploaded = api
        .upload_file(
            &workspace.id,
            "evidence.bin",
            "artifacts",
            false,
            "application/octet-stream",
            vec![0, 1, 2, 3],
        )
        .await
        .expect("upload file");
    assert!(
        api.upload_file(
            &workspace.id,
            "evidence.bin",
            "artifacts",
            false,
            "application/octet-stream",
            vec![4],
        )
        .await
        .is_err()
    );
    assert_eq!(
        api.download_file(&workspace.id, &uploaded.path)
            .await
            .expect("download upload"),
        [0, 1, 2, 3]
    );
    assert!(
        api.delete_file(&workspace.id, &uploaded.path)
            .await
            .expect("delete upload")
            .deleted
    );

    let artifact = api
        .create_artifact(
            &workspace.id,
            &CreateArtifact {
                name: "verification.md".to_owned(),
                media_type: "text/markdown".to_owned(),
                content: "# Verified".to_owned(),
                run_id: Some(run.id.clone()),
            },
        )
        .await
        .expect("create artifact");
    assert_eq!(
        api.download_artifact(&artifact.id)
            .await
            .expect("download artifact"),
        b"# Verified"
    );
    let draft = api
        .update_artifact_state(
            &artifact.id,
            &UpdateArtifactState {
                patch: std::collections::BTreeMap::from([("approved".to_owned(), json!(true))]),
                interaction: std::collections::BTreeMap::from([(
                    "control".to_owned(),
                    json!("approval-toggle"),
                )]),
                base_revision: Some(0),
            },
        )
        .await
        .expect("update artifact state");
    assert!(draft.dirty);
    assert_eq!(draft.revision, 1);
    let committed = api
        .commit_artifact_state(
            &artifact.id,
            &CommitArtifactState {
                send_to_agent: true,
                addressed_agent_id: None,
            },
        )
        .await
        .expect("commit artifact state");
    assert!(!committed.dirty);
    assert_eq!(committed.committed_revision, 1);
    assert!(
        api.workspace_git_status(&workspace.id)
            .await
            .expect("Git status")
            .repository
    );
    assert!(
        !api.download_workspace_archive(&workspace.id)
            .await
            .expect("workspace archive")
            .is_empty()
    );
}

#[tokio::test]
async fn deterministic_mock_stream_preserves_unknown_events() {
    let run_id = RunId::from("run_00000000000000000000000001");
    let mut fixture = MockFixture::minimal();
    fixture
        .events
        .insert(run_id.clone(), vec![envelope(1, "future.event")]);
    let api = MockPuntyApi::new(fixture);
    let mut stream = api
        .event_stream(&run_id, 0, &[])
        .await
        .expect("stream opens");
    let next = stream
        .next()
        .await
        .expect("one message")
        .expect("valid message");
    match next {
        EventStreamMessage::Event(event) => assert_eq!(event.event_kind.as_str(), "future.event"),
        EventStreamMessage::Heartbeat { .. } => panic!("expected event"),
    }
    assert!(stream.next().await.is_none());
}
