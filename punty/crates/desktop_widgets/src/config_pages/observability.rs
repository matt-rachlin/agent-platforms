use desktop_components::{BadgeTone, UiNode};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel, ResourceClass, ResourceState};

use crate::common::state_tone;

pub(super) struct ObservabilityPageFactory;

impl ConfigPageFactory for ObservabilityPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("observability")
    }

    fn label(&self) -> &'static str {
        "Observe"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::COMMAND
    }

    fn order(&self) -> i32 {
        45
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(ObservabilityPage {
            id: ConfigPageId::from("observability"),
        })
    }
}

struct ObservabilityPage {
    id: ConfigPageId,
}

impl ConfigPage for ObservabilityPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        let run = state.selected_run();
        let executions = state
            .executions
            .values()
            .filter(|job| state.selected_run_id.as_ref() == Some(&job.run_id))
            .collect::<Vec<_>>();
        let execution_rows = executions
            .iter()
            .rev()
            .take(100)
            .map(|job| {
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(job.tool_name.clone()),
                        UiNode::badge(job.state.as_str(), state_tone(job.state.as_str())),
                        UiNode::badge(job.backend.clone(), BadgeTone::Info),
                    ]),
                    UiNode::text(format!(
                        "{} · agent {} · execution {}",
                        job.completed_at
                            .as_deref()
                            .or(job.started_at.as_deref())
                            .unwrap_or(job.created_at.as_str()),
                        job.agent_instance_id
                            .as_ref()
                            .map(ToString::to_string)
                            .unwrap_or_else(|| "unassigned".to_owned()),
                        job.id
                    )),
                ])
                .with_id(format!("observe.execution.{}", job.id))
            })
            .collect();
        let event_rows = state
            .transcript_for_selected_run()
            .iter()
            .rev()
            .take(100)
            .map(|entry| {
                UiNode::row(vec![
                    UiNode::text(format!("#{:05}", entry.event.sequence)),
                    UiNode::badge(entry.event.event_kind.as_str(), BadgeTone::Neutral),
                    UiNode::text(entry.event.occurred_at.clone()),
                    UiNode::text(format!(
                        "{}:{}",
                        entry.event.actor.kind, entry.event.actor.id
                    )),
                ])
                .with_id(format!("observe.event.{}", entry.event.event_id))
            })
            .collect();
        let health = state.health.as_ref();
        let failures = executions
            .iter()
            .filter(|job| matches!(job.state.as_str(), "failed" | "expired"))
            .count();
        let running = executions
            .iter()
            .filter(|job| matches!(job.state.as_str(), "queued" | "running"))
            .count();
        let pending = state.pending_actions.len();
        let resource_rows = [
            ResourceClass::Health,
            ResourceClass::CanonicalEvents,
            ResourceClass::Executions,
            ResourceClass::Models,
            ResourceClass::Tools,
            ResourceClass::Artifacts,
        ]
        .into_iter()
        .map(|class| {
            let (label, tone) = match state.resource_state(class) {
                Some(ResourceState::Loading) => ("loading".to_owned(), BadgeTone::Info),
                Some(ResourceState::Ready) => ("ready".to_owned(), BadgeTone::Success),
                Some(ResourceState::Unavailable { reason }) => {
                    (format!("unavailable · {reason}"), BadgeTone::Warning)
                }
                Some(ResourceState::Failed { reason }) => {
                    (format!("failed · {reason}"), BadgeTone::Danger)
                }
                Some(ResourceState::Stale { reason }) => {
                    (format!("stale · {reason}"), BadgeTone::Warning)
                }
                None => ("not requested".to_owned(), BadgeTone::Neutral),
            };
            UiNode::row(vec![
                UiNode::text(format!("{class:?}")),
                UiNode::badge(label, tone),
            ])
        })
        .collect();

        UiNode::column(vec![
            UiNode::row(vec![
                UiNode::badge(
                    health.map_or("HEALTH UNKNOWN", |item| item.status.as_str()),
                    health.map_or(BadgeTone::Warning, |item| state_tone(&item.status)),
                ),
                UiNode::badge(format!("{running} ACTIVE JOBS"), BadgeTone::Info),
                UiNode::badge(
                    format!("{failures} FAILED JOBS"),
                    if failures == 0 {
                        BadgeTone::Success
                    } else {
                        BadgeTone::Danger
                    },
                ),
                UiNode::badge(format!("{pending} OPERATIONS"), BadgeTone::Neutral),
            ]),
            UiNode::panel(
                "observe.run",
                "Selected run telemetry",
                run.map(|run| run.id.to_string()),
                vec![
                    key_value("State", run.map_or("No run", |run| run.state.as_str())),
                    key_value(
                        "Cost",
                        &run.map_or_else(
                            || "Unknown".to_owned(),
                            |run| format!("${:.4} / ${:.2}", run.spent_usd, run.budget_usd),
                        ),
                    ),
                    key_value(
                        "Canonical events",
                        &state.transcript_for_selected_run().len().to_string(),
                    ),
                    key_value("Executions", &executions.len().to_string()),
                    key_value("Agents", &state.agents_for_selected_run().len().to_string()),
                    key_value("Tasks", &state.tasks_for_selected_run().len().to_string()),
                ],
            ),
            UiNode::list("observe.resources", "Projection health", resource_rows),
            list_or_empty(
                "observe.executions",
                "Execution timeline",
                "No execution jobs in the selected run",
                execution_rows,
            ),
            list_or_empty(
                "observe.events",
                "Recent canonical events",
                "No canonical events in the selected run",
                event_rows,
            ),
        ])
        .with_id("config.observability")
    }

    fn handle_event(&mut self, _event: &desktop_components::UiEvent) -> Option<DesktopAction> {
        None
    }
}

fn key_value(label: &str, value: &str) -> UiNode {
    let mut row = UiNode::row(vec![UiNode::text(label), UiNode::text(value)]);
    row.style.main_axis_alignment = desktop_components::MainAxisAlignment::SpaceBetween;
    row
}

fn list_or_empty(id: &str, label: &str, empty: &str, rows: Vec<UiNode>) -> UiNode {
    if rows.is_empty() {
        UiNode::column(vec![UiNode::text(label), UiNode::text(empty)])
            .with_id(format!("{id}.empty"))
    } else {
        UiNode::list(id, label, rows)
    }
}
