use std::collections::BTreeMap;
use std::sync::Arc;

use desktop_components::{BadgeTone, ScrollAxis, UiNode};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{DesktopAction, DesktopReadModel};
use desktop_terminal::{LogLevel, LogRecord, LogStreamKind, LogStreamModel};

use crate::common::{TypedWidgetFactory, WidgetBehavior, empty_or_list, event_parts};

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<RuntimeTerminal>::new(
        WidgetDescriptor {
            id: WidgetId::from("runtime-terminal"),
            title: "Runtime stream",
            icon: desktop_theme::icon_ids::COMMAND,
            default_region: DockRegion::Bottom,
            min_size: LogicalSize {
                width: 420.0,
                height: 130.0,
            },
            preferred_size: LogicalSize {
                width: 980.0,
                height: 230.0,
            },
            singleton: false,
            capabilities: &[
                WidgetCapability::Search,
                WidgetCapability::Commands,
                WidgetCapability::Resize,
                WidgetCapability::Collapse,
            ],
        },
    ))
}

struct RuntimeTerminal {
    model: LogStreamModel,
    run_id: Option<desktop_api::RunId>,
    observed_jobs: BTreeMap<String, String>,
    next_sequence: u64,
    query: String,
}

impl Default for RuntimeTerminal {
    fn default() -> Self {
        Self {
            model: LogStreamModel::with_default_limits(),
            run_id: None,
            observed_jobs: BTreeMap::new(),
            next_sequence: 1,
            query: String::new(),
        }
    }
}

impl WidgetBehavior for RuntimeTerminal {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        if self.run_id != state.selected_run_id {
            self.run_id = state.selected_run_id.clone();
            self.model.clear_local_view();
            self.observed_jobs.clear();
            self.next_sequence = 1;
        }
        let mut jobs: Vec<_> = state
            .executions
            .values()
            .filter(|job| state.selected_run_id.as_ref() == Some(&job.run_id))
            .collect();
        jobs.sort_by_key(|job| job.created_at.as_str());
        for job in jobs {
            let fingerprint =
                serde_json::to_string(job).unwrap_or_else(|_| format!("{}:{}", job.id, job.state));
            if self.observed_jobs.get(job.id.as_str()) == Some(&fingerprint) {
                continue;
            }
            self.observed_jobs
                .insert(job.id.to_string(), fingerprint.clone());
            let record = execution_record(job, self.next_sequence, &fingerprint);
            self.next_sequence = self.next_sequence.saturating_add(1);
            let _ = self.model.ingest(record);
        }

        let count = self.model.filtered_count();
        let start = count.saturating_sub(500);
        let rows = self
            .model
            .visible_window(start, 500)
            .into_iter()
            .map(|record| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::badge(record.stream.label(), BadgeTone::Info),
                        UiNode::badge(format!("{:?}", record.level), level_tone(&record.level)),
                        UiNode::text(format!("{} · #{}", record.occurred_at, record.sequence)),
                    ]),
                    UiNode::text(record.text.clone()),
                ])
                .with_id(format!("runtime.record.{}", stable_record_id(&record.id)))
            })
            .collect();
        let paused = self.model.is_paused();
        let unseen = self.model.unseen_count();
        let following = self.model.is_following();
        UiNode::panel(
            "widget.runtime",
            "Runtime stream",
            Some(if paused {
                format!("Paused at a local watermark · {unseen} newer record(s)")
            } else if following {
                format!("Following persisted execution output · {count} matching record(s)")
            } else {
                format!("Follow disabled · {unseen} newer record(s)")
            }),
            vec![
                UiNode::row(vec![
                    UiNode::text_input(
                        "runtime.search",
                        "Search runtime output",
                        self.query.clone(),
                        "Search tool, state, or output",
                        "runtime.search",
                    ),
                    UiNode::button(
                        "runtime.pause",
                        if paused { "Resume" } else { "Pause" },
                        "runtime.pause",
                    ),
                    UiNode::button(
                        "runtime.follow",
                        if following { "Following" } else { "Follow" },
                        "runtime.follow",
                    ),
                    UiNode::button("runtime.clear", "Clear view", "runtime.clear"),
                ]),
                UiNode::scroll(
                    ScrollAxis::Vertical,
                    empty_or_list(
                        "runtime.rows",
                        "Execution output",
                        "No matching runtime output",
                        rows,
                    ),
                ),
            ],
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        match action {
            "runtime.search" => {
                self.query = value.unwrap_or_default().to_owned();
                let mut filter = self.model.filter().clone();
                filter.query.clone_from(&self.query);
                self.model.set_filter(filter);
            }
            "runtime.pause" => {
                if self.model.is_paused() {
                    self.model.resume();
                } else {
                    self.model.pause();
                }
            }
            "runtime.follow" => {
                self.model.set_following(!self.model.is_following());
            }
            "runtime.clear" => self.model.clear_local_view(),
            _ => {}
        }
        None
    }
}

fn execution_record(
    job: &desktop_api::ExecutionJob,
    sequence: u64,
    fingerprint: &str,
) -> LogRecord {
    let (text, fields) = job.result.as_ref().map_or_else(
        || {
            let detail = if job.envelope.is_empty() {
                format!("{} on {} is {}", job.tool_name, job.backend, job.state)
            } else {
                bounded_json(&job.envelope, 32_000)
            };
            (detail, job.envelope.clone())
        },
        |result| (bounded_json(result, 32_000), result.clone()),
    );
    let level = match job.state.as_str() {
        "failed" | "expired" => LogLevel::Error,
        "cancelled" | "cancel_requested" => LogLevel::Warn,
        "queued" => LogLevel::Debug,
        _ => LogLevel::Info,
    };
    let suffix = fingerprint.bytes().fold(0_u64, |hash, byte| {
        hash.wrapping_mul(109).wrapping_add(u64::from(byte))
    });
    LogRecord {
        id: format!("{}-{suffix:016x}", job.id),
        sequence,
        occurred_at: job
            .completed_at
            .as_deref()
            .or(job.started_at.as_deref())
            .unwrap_or(job.created_at.as_str())
            .to_owned(),
        stream: LogStreamKind::Tool,
        level,
        agent_id: job.agent_instance_id.as_ref().map(ToString::to_string),
        job_id: Some(job.id.to_string()),
        text,
        fields,
    }
}

fn bounded_json(value: &desktop_api::JsonObject, max_bytes: usize) -> String {
    let mut rendered = serde_json::to_string_pretty(value)
        .unwrap_or_else(|_| "{\"error\":\"unrenderable output\"}".to_owned());
    if rendered.len() > max_bytes {
        let mut end = max_bytes;
        while !rendered.is_char_boundary(end) {
            end -= 1;
        }
        rendered.truncate(end);
        rendered.push_str("… [open full runtime]");
    }
    rendered
}

fn level_tone(level: &LogLevel) -> BadgeTone {
    match level {
        LogLevel::Error => BadgeTone::Danger,
        LogLevel::Warn => BadgeTone::Warning,
        LogLevel::Info => BadgeTone::Success,
        LogLevel::Trace | LogLevel::Debug | LogLevel::Unknown(_) => BadgeTone::Neutral,
    }
}

fn stable_record_id(value: &str) -> String {
    value
        .chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() || matches!(character, '.' | '-' | '_') {
                character
            } else {
                '_'
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use desktop_api::{
        AgentInstanceId, ExecutionId, ExecutionJob, ExecutionState, RunId, WorkspaceId,
    };
    use desktop_components::{UiActionId, UiEvent, UiId};

    use super::*;

    fn execution(id: &str, state: &str) -> ExecutionJob {
        ExecutionJob {
            id: ExecutionId::new(id),
            workspace_id: WorkspaceId::new("workspace-test"),
            run_id: RunId::new("run-test"),
            agent_instance_id: Some(AgentInstanceId::new("agent-test")),
            tool_call_id: None,
            tool_name: "shell".to_owned(),
            backend: "mock".to_owned(),
            state: ExecutionState::new(state),
            envelope: desktop_api::JsonObject::new(),
            result: None,
            created_at: "2026-08-10T00:00:00Z".to_owned(),
            started_at: None,
            completed_at: None,
            extra: desktop_api::JsonObject::new(),
        }
    }

    fn activate(action: &str) -> UiEvent {
        UiEvent::Activated {
            source: UiId::from("test-control"),
            action: UiActionId::new(format!("{action}::terminal-test")),
        }
    }

    #[test]
    fn pause_freezes_the_visible_watermark_while_new_execution_facts_ingest() {
        let instance = WidgetInstanceId::from("terminal-test");
        let mut terminal = RuntimeTerminal::default();
        let mut state = DesktopReadModel {
            selected_run_id: Some(RunId::new("run-test")),
            ..DesktopReadModel::default()
        };
        state
            .executions
            .insert(ExecutionId::new("job-1"), execution("job-1", "running"));
        terminal.render(&instance, &state);
        assert_eq!(terminal.model.filtered_count(), 1);

        terminal.handle_event(&instance, &activate("runtime.pause"));
        state
            .executions
            .insert(ExecutionId::new("job-2"), execution("job-2", "queued"));
        terminal.render(&instance, &state);
        assert_eq!(terminal.model.len(), 2);
        assert_eq!(terminal.model.filtered_count(), 1);
        assert_eq!(terminal.model.unseen_count(), 1);

        terminal.handle_event(&instance, &activate("runtime.pause"));
        assert_eq!(terminal.model.filtered_count(), 2);
        assert_eq!(terminal.model.unseen_count(), 0);
    }

    #[test]
    fn clear_does_not_restore_unchanged_authoritative_rows_on_the_next_revision() {
        let instance = WidgetInstanceId::from("terminal-test");
        let mut terminal = RuntimeTerminal::default();
        let mut state = DesktopReadModel {
            selected_run_id: Some(RunId::new("run-test")),
            ..DesktopReadModel::default()
        };
        state
            .executions
            .insert(ExecutionId::new("job-1"), execution("job-1", "running"));
        terminal.render(&instance, &state);
        assert_eq!(terminal.model.len(), 1);

        terminal.handle_event(&instance, &activate("runtime.clear"));
        terminal.render(&instance, &state);
        assert!(terminal.model.is_empty());

        state
            .executions
            .get_mut(&ExecutionId::new("job-1"))
            .unwrap()
            .state = ExecutionState::new("completed");
        terminal.render(&instance, &state);
        assert_eq!(terminal.model.len(), 1);
    }
}
