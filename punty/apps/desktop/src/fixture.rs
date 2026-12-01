#![cfg(feature = "fixtures")]

use std::collections::BTreeMap;

use desktop_api::{
    Actor, AgentCapabilities, AgentDefinition, AgentDefinitionId, AgentInstance, AgentInstanceId,
    AgentInstructions, AgentModelPolicy, AgentState, AggregateRef, Approval, ApprovalId,
    ApprovalState, Artifact, ArtifactId, Capabilities, EventEnvelope, EventId, EventKind,
    ExecutionId, ExecutionJob, ExecutionState, FileEntry, GitBranch, GitStatusEntry, GitStatusKind,
    Health, InteractionMode, JsonObject, ModelEntry, ReasoningEffort, Run, RunId, RunState,
    Schedule, ScheduleId, ScheduleStatus, ScheduleTiming, Task, TaskId, TaskState, TeamInstance,
    TeamInstanceId, TeamState, ToolManifest, Workspace, WorkspaceGitDiff, WorkspaceGitDiffQuery,
    WorkspaceGitStatus, WorkspaceId, WorkspaceState,
};
use desktop_state::{
    ConfigPageId, ConnectionState, DesktopReadModel, InferencePreferences, TranscriptEntry,
};
use desktop_testing::{FixtureFileKind, WorkbenchFixture};
use serde_json::{Value, json};

pub fn project_fixture(fixture: &WorkbenchFixture) -> DesktopReadModel {
    let mut model = DesktopReadModel {
        revision: 1,
        ..DesktopReadModel::default()
    };
    let workspace_id = WorkspaceId::new(&fixture.workspace_id);
    let run_id = RunId::new(&fixture.run.id);
    model.connection = ConnectionState::Connected {
        run_id: Some(run_id.clone()),
        sequence: fixture.connection.last_sequence,
    };
    model.health = Some(Health {
        status: "ok".into(),
        mode: "fixture".into(),
        database: "deterministic".into(),
        database_backend: "fixture".into(),
        execution_backends: JsonObject::new(),
        event_vocabulary_size: 109,
        nats: Value::Null,
        lancedb: Value::Null,
        extra: JsonObject::new(),
    });
    model.capabilities = Some(Capabilities {
        mode: "fixture".into(),
        runtime: "deterministic".into(),
        features: BTreeMap::from([
            ("canonical_events".into(), Value::Bool(true)),
            ("dynamic_agents".into(), Value::Bool(true)),
            ("sse".into(), Value::Bool(true)),
        ]),
        extra: JsonObject::new(),
    });
    model.workspaces.insert(
        workspace_id.clone(),
        Workspace {
            id: workspace_id.clone(),
            name: fixture.workspace_name.clone(),
            root_path: format!("/fixtures/{}", fixture.workspace_name),
            state: WorkspaceState::new("active"),
            version: 1,
            created_at: fixture.generated_at.clone(),
            updated_at: fixture.generated_at.clone(),
            extra: JsonObject::new(),
        },
    );
    model.selected_workspace_id = Some(workspace_id.clone());
    model.selected_run_id = Some(run_id.clone());

    let current_run = run_from_fixture(
        FixtureRunProjection {
            id: &fixture.run.id,
            title: &fixture.run.title,
            state: &fixture.run.state,
            selection: &fixture.run.model_requested,
            budget: fixture.run.budget_usd,
            spent: fixture.run.spent_usd,
            timestamp: &fixture.generated_at,
        },
        &workspace_id,
    );
    model.runs.insert(current_run.id.clone(), current_run);
    for conversation in &fixture.conversations {
        if conversation.run_id == fixture.run.id {
            continue;
        }
        let run = run_from_fixture(
            FixtureRunProjection {
                id: &conversation.run_id,
                title: &conversation.title,
                state: &conversation.state,
                selection: &fixture.run.model_requested,
                budget: fixture.run.budget_usd,
                spent: fixture.run.spent_usd,
                timestamp: &conversation.last_activity,
            },
            &workspace_id,
        );
        model.runs.insert(run.id.clone(), run);
    }

    for (ordinal, task) in fixture.tasks.iter().enumerate() {
        let value = Task {
            id: TaskId::new(&task.id),
            run_id: run_id.clone(),
            title: task.title.clone(),
            description: task.description.clone(),
            state: TaskState::new(&task.state),
            assignee_agent_instance_id: task.assignee.as_deref().map(AgentInstanceId::new),
            ordinal: ordinal as u64,
            version: 1,
            created_at: fixture.generated_at.clone(),
            updated_at: fixture.generated_at.clone(),
            extra: BTreeMap::from([("color_token".into(), json!(task.color_token))]),
        };
        model.tasks.insert(value.id.clone(), value);
    }
    for agent in &fixture.agents {
        let value = AgentInstance {
            id: AgentInstanceId::new(&agent.id),
            run_id: run_id.clone(),
            definition_id: AgentDefinitionId::new(format!("definition_fixture_{}", agent.id)),
            name: agent.name.clone(),
            title: agent.title.clone(),
            state: AgentState::new(&agent.state),
            parent_agent_instance_id: agent.parent_id.as_deref().map(AgentInstanceId::new),
            model_profile: "logical".into(),
            workspace_path: Some(format!("/fixtures/{}", fixture.workspace_name)),
            version: 1,
            created_at: fixture.generated_at.clone(),
            updated_at: fixture.generated_at.clone(),
            extra: BTreeMap::from([
                ("activity".into(), json!(agent.activity)),
                ("color_token".into(), json!(agent.color_token)),
            ]),
        };
        model.agents.insert(value.id.clone(), value);
    }
    let members: Vec<_> = fixture
        .agents
        .iter()
        .map(|agent| AgentInstanceId::new(&agent.id))
        .collect();
    if !members.is_empty() {
        let team = TeamInstance {
            id: TeamInstanceId::new("team_fixture"),
            run_id: run_id.clone(),
            topology: "dynamic".into(),
            state: TeamState::new("active"),
            root_agent_instance_id: members.first().cloned(),
            member_ids: members,
            definition: BTreeMap::from([("source".into(), json!("desktop fixture"))]),
            created_at: fixture.generated_at.clone(),
            updated_at: fixture.generated_at.clone(),
            extra: JsonObject::new(),
        };
        model.teams.insert(team.id.clone(), team);
    }
    if let Some(root) = fixture.agents.first() {
        model
            .active_agent_by_run
            .insert(run_id.clone(), AgentInstanceId::new(&root.id));
    }
    seed_fixture_executions(&mut model, fixture, &workspace_id, &run_id);

    let (provider, selected_model) = fixture
        .run
        .model_effective
        .split_once(':')
        .unwrap_or(("fixture", fixture.run.model_effective.as_str()));
    model.models.push(ModelEntry {
        provider: provider.into(),
        model: selected_model.into(),
        profiles: vec!["logical".into()],
        capabilities: vec!["reasoning".into(), "tools".into()],
        context_tokens: 131_072,
        local: false,
        enabled: true,
        healthy: true,
        priority: 1,
        cost_input_per_million: 0.0,
        cost_output_per_million: 0.0,
        metadata: JsonObject::new(),
        extra: JsonObject::new(),
    });
    model.inference_preferences_by_run.insert(
        run_id.clone(),
        InferencePreferences {
            mode: parse_mode(&fixture.run.mode),
            model_profile_override: None,
            reasoning_effort: parse_reasoning(&fixture.run.thinking),
        },
    );
    seed_config_pages(&mut model, fixture, &workspace_id, &fixture.generated_at);

    let mut transcript = Vec::with_capacity(fixture.transcript.len());
    for entry in &fixture.transcript {
        let content = serde_json::to_value(&entry.content).unwrap_or(Value::Null);
        let kind = content
            .get("kind")
            .and_then(Value::as_str)
            .unwrap_or("unknown");
        let event_kind = fixture_event_kind(kind, &content, &entry.actor_kind);
        let mut payload = fixture_payload(kind, &content);
        if let Some(artifact) =
            artifact_from_content(&content, &workspace_id, &run_id, &entry.occurred_at)
        {
            payload.insert("artifact_id".into(), json!(artifact.id.to_string()));
            payload.insert("id".into(), json!(artifact.id.to_string()));
            model.artifacts.insert(artifact.id.clone(), artifact);
        }
        if kind == "approval" {
            let approval =
                approval_from_content(&content, &workspace_id, &run_id, &entry.occurred_at);
            payload.insert("approval_id".into(), json!(approval.id.to_string()));
            model.approvals.insert(approval.id.clone(), approval);
        }
        let event = EventEnvelope {
            event_id: EventId::new(&entry.event_id),
            event_kind: EventKind::new(event_kind),
            event_version: 1,
            sequence: entry.sequence,
            global_sequence: entry.sequence,
            occurred_at: entry.occurred_at.clone(),
            workspace_id: workspace_id.clone(),
            run_id: Some(run_id.clone()),
            turn_id: None,
            task_id: None,
            agent_instance_id: content
                .get("agent_id")
                .and_then(Value::as_str)
                .map(AgentInstanceId::new),
            aggregate: AggregateRef {
                kind: kind.into(),
                id: entry.event_id.clone(),
                extra: JsonObject::new(),
            },
            actor: Actor {
                kind: entry.actor_kind.clone(),
                id: entry.actor_label.clone(),
                extra: JsonObject::new(),
            },
            correlation_id: "fixture-correlation".into(),
            causation_id: None,
            payload,
            metadata: BTreeMap::from([("fixture".into(), Value::Bool(true))]),
            previous_hash: None,
            event_hash: format!("fixture-hash-{}", entry.sequence),
            extra: JsonObject::new(),
        };
        transcript.push(TranscriptEntry::from_event(event));
    }
    transcript.sort_by_key(|entry| entry.event.sequence);
    model.transcripts.insert(run_id, transcript);
    let projected_sequence = fixture
        .transcript
        .iter()
        .map(|entry| entry.sequence)
        .max()
        .map_or(fixture.connection.last_sequence, |sequence| {
            fixture.connection.last_sequence.max(sequence)
        });
    model.connection = ConnectionState::Connected {
        run_id: model.selected_run_id.clone(),
        sequence: projected_sequence,
    };

    let mut files = Vec::new();
    flatten_files(&fixture.file_tree, &mut files);
    let git_entries = files
        .iter()
        .filter_map(|entry| {
            let state = entry.extra.get("git_state")?.as_str()?;
            Some(GitStatusEntry {
                path: entry.path.clone(),
                original_path: None,
                kind: GitStatusKind::new(state),
                index_status: if state == "added" { "A" } else { "." }.into(),
                worktree_status: if state == "modified" { "M" } else { "." }.into(),
                submodule: None,
                rename_score: None,
                extra: JsonObject::new(),
            })
        })
        .collect::<Vec<_>>();
    model.workspace_files.insert(workspace_id.clone(), files);
    model.workspace_git_statuses.insert(
        workspace_id.clone(),
        WorkspaceGitStatus {
            workspace_id: workspace_id.clone(),
            workspace_state: WorkspaceState::new("active"),
            repository: true,
            clean: git_entries.is_empty(),
            branch: Some(GitBranch {
                head: Some("feature/workspace-browser".into()),
                oid: Some("31fd9a8".into()),
                upstream: Some("origin/feature/workspace-browser".into()),
                ahead: 3,
                behind: 0,
                detached: false,
                unborn: false,
                extra: JsonObject::new(),
            }),
            entries: git_entries,
            truncated: false,
            extra: JsonObject::new(),
        },
    );
    let diff_query = WorkspaceGitDiffQuery::default();
    model
        .workspace_git_diff_query_by_workspace
        .insert(workspace_id.clone(), diff_query.clone());
    model.workspace_git_diffs.insert(
        workspace_id.clone(),
        BTreeMap::from([(
            diff_query,
            WorkspaceGitDiff {
                workspace_id,
                workspace_state: WorkspaceState::new("active"),
                repository: true,
                diff: "@@ -1,2 +1,3 @@\n modular desktop workbench\n+bounded Git projection\n"
                    .into(),
                staged: false,
                path: None,
                context_lines: 3,
                truncated: false,
                output_bytes: 68,
                extra: JsonObject::new(),
            },
        )]),
    );
    model.active_config_page = ConfigPageId::new(&fixture.selected_config_page);
    model
}

/// Project fixture-only terminal evidence through the same execution collection consumed by the
/// runtime widget. Live mode never calls this adapter: its executions remain backend-authoritative.
fn seed_fixture_executions(
    model: &mut DesktopReadModel,
    fixture: &WorkbenchFixture,
    workspace_id: &WorkspaceId,
    run_id: &RunId,
) {
    let mut job_order = Vec::new();
    let mut record_indices = BTreeMap::<String, Vec<usize>>::new();
    for (index, record) in fixture.terminal.iter().enumerate() {
        let job_id = record
            .job_id
            .clone()
            .unwrap_or_else(|| format!("fixture-log-{}", record.id));
        if !record_indices.contains_key(&job_id) {
            job_order.push(job_id.clone());
        }
        record_indices.entry(job_id).or_default().push(index);
    }

    for job_id in job_order {
        let Some(mut indices) = record_indices.remove(&job_id) else {
            continue;
        };
        indices.sort_by_key(|index| fixture.terminal[*index].sequence);
        let Some(first) = indices.first().map(|index| &fixture.terminal[*index]) else {
            continue;
        };
        let last = indices
            .last()
            .map(|index| &fixture.terminal[*index])
            .unwrap_or(first);
        let failed = indices.iter().any(|index| {
            format!("{:?}", fixture.terminal[*index].level).eq_ignore_ascii_case("error")
        });
        let tool_name = indices
            .iter()
            .find_map(|index| {
                fixture.terminal[*index]
                    .text
                    .strip_prefix("tool.call ")
                    .and_then(|text| text.split_whitespace().next())
            })
            .unwrap_or("fixture.runtime")
            .to_owned();
        let logs = indices
            .iter()
            .map(|index| {
                let record = &fixture.terminal[*index];
                json!({
                    "id": record.id,
                    "sequence": record.sequence,
                    "occurred_at": record.occurred_at,
                    "stream": record.stream.label(),
                    "level": format!("{:?}", record.level).to_lowercase(),
                    "agent_id": record.agent_id,
                    "job_id": record.job_id,
                    "text": record.text,
                    "fields": record.fields,
                })
            })
            .collect();
        let execution = ExecutionJob {
            id: ExecutionId::new(&job_id),
            workspace_id: workspace_id.clone(),
            run_id: run_id.clone(),
            agent_instance_id: first.agent_id.as_deref().map(AgentInstanceId::new),
            tool_call_id: Some(job_id.clone()),
            tool_name,
            backend: "fixture".into(),
            state: ExecutionState::new(if failed { "failed" } else { "completed" }),
            envelope: BTreeMap::from([
                ("fixture".into(), Value::Bool(true)),
                ("record_count".into(), json!(indices.len())),
            ]),
            result: Some(BTreeMap::from([
                ("logs".into(), Value::Array(logs)),
                ("summary".into(), Value::String(last.text.clone())),
            ])),
            created_at: first.occurred_at.clone(),
            started_at: Some(first.occurred_at.clone()),
            completed_at: Some(last.occurred_at.clone()),
            extra: BTreeMap::from([("source".into(), json!("desktop-fixture-terminal"))]),
        };
        model.executions.insert(execution.id.clone(), execution);
    }
}

fn seed_config_pages(
    model: &mut DesktopReadModel,
    fixture: &WorkbenchFixture,
    workspace_id: &WorkspaceId,
    timestamp: &str,
) {
    for page in &fixture.config_pages {
        match page.id.as_str() {
            "tools" => {
                for item in &page.items {
                    let tool = ToolManifest {
                        name: item.id.clone(),
                        version: "fixture-v1".into(),
                        title: item.title.clone(),
                        description: item.summary.clone(),
                        source: "desktop-fixture".into(),
                        side_effect: "none".into(),
                        execution_backend: "fixture".into(),
                        timeout_seconds: 30,
                        enabled: item.state != "disabled",
                        trust: "trusted".into(),
                        input_schema: JsonObject::new(),
                        output_schema: JsonObject::new(),
                        extra: item.detail.clone(),
                    };
                    model.tools.insert(tool.name.clone(), tool);
                }
            }
            "agent" => {
                for item in &page.items {
                    model.agent_definitions.push(AgentDefinition {
                        id: Some(AgentDefinitionId::new(&item.id)),
                        schema_version: 1,
                        version: Some("fixture-v1".into()),
                        name: item.id.clone(),
                        title: item.title.clone(),
                        description: item.summary.clone(),
                        source: "desktop-fixture".into(),
                        status: item.state.clone(),
                        instructions: AgentInstructions {
                            system: "Deterministic fixture agent instructions.".into(),
                            task_template: None,
                            modules: Vec::new(),
                            examples: Vec::new(),
                            extra: JsonObject::new(),
                        },
                        model_policy: AgentModelPolicy {
                            profile: "logical".into(),
                            model_selection: None,
                            extra: JsonObject::new(),
                        },
                        capabilities: AgentCapabilities {
                            tools: model.tools.keys().cloned().collect(),
                            maximum_side_effect: "workspace_write".into(),
                            connection_ids: Vec::new(),
                            mcp_servers: Vec::new(),
                            api_scopes: Vec::new(),
                            extra: JsonObject::new(),
                        },
                        extra: item.detail.clone(),
                    });
                }
            }
            "cron" => {
                for item in &page.items {
                    let schedule = Schedule {
                        id: ScheduleId::new(&item.id),
                        workspace_id: workspace_id.clone(),
                        title: item.title.clone(),
                        prompt: item.summary.clone(),
                        mode: InteractionMode::Review,
                        agent_definition_id: AgentDefinitionId::new("root-architect"),
                        model_profile: "logical".into(),
                        model_selection: None,
                        budget_usd: 2.0,
                        enabled: item.state == "enabled",
                        status: ScheduleStatus::new(&item.state),
                        schedule: ScheduleTiming::Daily {
                            local_time: "02:00".into(),
                            timezone: "America/New_York".into(),
                        },
                        next_run_at: Some("2026-08-11T06:00:00Z".into()),
                        last_run_at: None,
                        last_run_id: None,
                        last_error: None,
                        version: 1,
                        created_at: timestamp.into(),
                        updated_at: timestamp.into(),
                        archived_at: None,
                        extra: item.detail.clone(),
                    };
                    model.schedules.insert(schedule.id.clone(), schedule);
                }
            }
            _ => {}
        }
    }
}

struct FixtureRunProjection<'a> {
    id: &'a str,
    title: &'a str,
    state: &'a str,
    selection: &'a str,
    budget: f64,
    spent: f64,
    timestamp: &'a str,
}

fn run_from_fixture(value: FixtureRunProjection<'_>, workspace_id: &WorkspaceId) -> Run {
    Run {
        id: RunId::new(value.id),
        workspace_id: workspace_id.clone(),
        title: value.title.into(),
        state: RunState::new(value.state),
        root_agent: "root-architect".into(),
        root_agent_definition_id: None,
        model_profile: "logical".into(),
        model_selection: Some(value.selection.into()),
        budget_usd: value.budget,
        spent_usd: value.spent,
        version: 1,
        created_at: value.timestamp.into(),
        updated_at: value.timestamp.into(),
        extra: JsonObject::new(),
    }
}

fn fixture_event_kind(kind: &str, content: &Value, actor_kind: &str) -> String {
    match kind {
        "html_artifact" | "image" | "file" => "artifact.created".into(),
        "approval" => "approval.requested".into(),
        "plan" => "plan.created".into(),
        "tool" if content.get("state").and_then(Value::as_str) == Some("failed") => {
            "tool.call_failed".into()
        }
        "tool" => "tool.call_completed".into(),
        "agent_event" => content
            .get("event_kind")
            .and_then(Value::as_str)
            .unwrap_or("agent.instance_started")
            .into(),
        _ if actor_kind == "operator" => "turn.started".into(),
        _ if actor_kind == "agent" => "agent.message_sent".into(),
        _ => "system.status_changed".into(),
    }
}

fn fixture_payload(kind: &str, content: &Value) -> JsonObject {
    let summary = match kind {
        "text" => content.get("text"),
        "markdown" => content.get("source"),
        "code" => content.get("code"),
        _ => content
            .get("summary")
            .or_else(|| content.get("title"))
            .or_else(|| content.get("display_name")),
    }
    .and_then(Value::as_str)
    .unwrap_or(kind)
    .to_owned();
    BTreeMap::from([
        ("content".into(), Value::String(summary)),
        ("fixture_content".into(), content.clone()),
    ])
}

fn artifact_from_content(
    content: &Value,
    workspace_id: &WorkspaceId,
    run_id: &RunId,
    timestamp: &str,
) -> Option<Artifact> {
    let value = content.get("artifact")?;
    Some(Artifact {
        id: ArtifactId::new(value.get("id")?.as_str()?),
        workspace_id: workspace_id.clone(),
        run_id: Some(run_id.clone()),
        name: value.get("name")?.as_str()?.into(),
        media_type: value.get("media_type")?.as_str()?.into(),
        sha256: value.get("sha256")?.as_str()?.into(),
        size_bytes: value.get("size_bytes")?.as_u64()?,
        metadata: value
            .get("metadata")
            .and_then(Value::as_object)
            .map(|value| value.clone().into_iter().collect())
            .unwrap_or_default(),
        created_at: timestamp.into(),
        extra: JsonObject::new(),
    })
}

fn approval_from_content(
    content: &Value,
    workspace_id: &WorkspaceId,
    run_id: &RunId,
    timestamp: &str,
) -> Approval {
    let state = content
        .get("state")
        .and_then(Value::as_str)
        .unwrap_or("pending");
    Approval {
        id: ApprovalId::new(
            content
                .get("approval_id")
                .and_then(Value::as_str)
                .unwrap_or("approval_fixture"),
        ),
        workspace_id: workspace_id.clone(),
        run_id: run_id.clone(),
        state: ApprovalState::new(state),
        kind: "fixture".into(),
        title: content
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("Operator approval")
            .into(),
        summary: content
            .get("summary")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .into(),
        details: JsonObject::new(),
        created_at: timestamp.into(),
        decided_at: None,
        decision_comment: None,
        extra: JsonObject::new(),
    }
}

fn flatten_files(node: &desktop_testing::FixtureFileNode, output: &mut Vec<FileEntry>) {
    if !node.path.is_empty() {
        output.push(FileEntry {
            path: node.path.clone(),
            kind: match &node.kind {
                FixtureFileKind::Directory => "directory",
                FixtureFileKind::File => "file",
                FixtureFileKind::Symlink => "symlink",
            }
            .into(),
            size_bytes: if node.kind == FixtureFileKind::File {
                4_096
            } else {
                0
            },
            modified_ns: 0,
            extra: node
                .git_state
                .as_ref()
                .map(|state| BTreeMap::from([("git_state".into(), json!(state))]))
                .unwrap_or_default(),
        });
    }
    for child in &node.children {
        flatten_files(child, output);
    }
}

fn parse_mode(value: &str) -> InteractionMode {
    match value {
        "plan" => InteractionMode::Plan,
        "execute" => InteractionMode::Execute,
        "review" => InteractionMode::Review,
        _ => InteractionMode::Discuss,
    }
}

fn parse_reasoning(value: &str) -> Option<ReasoningEffort> {
    Some(match value {
        "none" => ReasoningEffort::None,
        "enabled" => ReasoningEffort::Enabled,
        "minimal" => ReasoningEffort::Minimal,
        "low" => ReasoningEffort::Low,
        "medium" => ReasoningEffort::Medium,
        "high" => ReasoningEffort::High,
        "xhigh" | "very-high" => ReasoningEffort::Xhigh,
        "max" | "ultra" => ReasoningEffort::Max,
        _ => return None,
    })
}

#[cfg(test)]
mod tests {
    use desktop_testing::{DeterministicFixtureProvider, FixtureProvider, FixtureScenario};

    use super::*;

    #[test]
    fn every_named_scenario_projects_into_the_production_read_model() {
        for scenario in FixtureScenario::ALL {
            let fixture = DeterministicFixtureProvider
                .load(scenario)
                .expect("named fixture");
            let model = project_fixture(&fixture);
            let workspace_id = WorkspaceId::new(&fixture.workspace_id);
            let run_id = RunId::new(&fixture.run.id);
            assert_eq!(model.selected_workspace_id.as_ref(), Some(&workspace_id));
            assert_eq!(model.selected_run_id.as_ref(), Some(&run_id));
            assert!(model.workspaces.contains_key(&workspace_id));
            assert!(model.runs.contains_key(&run_id));
            assert_eq!(
                model.transcripts.get(&run_id).map(Vec::len),
                Some(fixture.transcript.len())
            );
            assert_eq!(model.executions.is_empty(), fixture.terminal.is_empty());
            assert!(
                model
                    .transcripts
                    .get(&run_id)
                    .expect("fixture transcript")
                    .windows(2)
                    .all(|window| window[0].event.sequence <= window[1].event.sequence)
            );
            assert!(model.workspace_files.contains_key(&workspace_id));
            assert_eq!(
                model.active_config_page,
                ConfigPageId::new(&fixture.selected_config_page)
            );
        }
    }

    #[test]
    fn fixture_projection_preserves_management_catalogs() {
        let fixture = DeterministicFixtureProvider
            .load(FixtureScenario::ConfigPages)
            .expect("config fixture");
        let model = project_fixture(&fixture);
        assert!(!model.tools.is_empty());
        assert!(!model.agent_definitions.is_empty());
        assert!(!model.schedules.is_empty());
        assert!(!model.models.is_empty());
    }

    #[test]
    fn fixture_terminal_records_are_projected_in_sequence_order() {
        let fixture = DeterministicFixtureProvider
            .load(FixtureScenario::FullWorkbench)
            .expect("workbench fixture");
        let model = project_fixture(&fixture);
        let execution = model.executions.values().next().expect("fixture execution");
        assert_eq!(execution.backend, "fixture");
        assert_eq!(execution.state.as_str(), "completed");
        let logs = execution
            .result
            .as_ref()
            .and_then(|result| result.get("logs"))
            .and_then(Value::as_array)
            .expect("ordered fixture logs");
        assert_eq!(logs.len(), fixture.terminal.len());
        assert!(
            logs.windows(2)
                .all(|window| { window[0]["sequence"].as_u64() <= window[1]["sequence"].as_u64() })
        );
    }

    #[test]
    fn failed_fixture_terminal_marks_the_execution_failed() {
        let fixture = DeterministicFixtureProvider
            .load(FixtureScenario::FailedRun)
            .expect("failed fixture");
        let model = project_fixture(&fixture);
        let execution = model.executions.values().next().expect("fixture execution");
        assert_eq!(execution.state.as_str(), "failed");
        assert_eq!(
            execution
                .result
                .as_ref()
                .and_then(|result| result.get("summary"))
                .and_then(Value::as_str),
            Some("error: assertion failed in workspace path containment")
        );
    }
}
