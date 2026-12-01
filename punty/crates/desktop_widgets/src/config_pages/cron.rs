use std::collections::BTreeMap;

use desktop_api::{
    AgentDefinitionId, CreateSchedule, InteractionMode, Schedule, ScheduleId, ScheduleTiming,
    UpdateSchedule, WorkspaceId,
};
use desktop_components::{BadgeTone, SelectOption, UiEvent, UiNode, UiNodeKind};
use desktop_shell::{ConfigPage, ConfigPageFactory};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel};

use super::tools::{decode, encode};
use crate::common::state_tone;

pub(super) struct CronPageFactory;

impl ConfigPageFactory for CronPageFactory {
    fn id(&self) -> ConfigPageId {
        ConfigPageId::from("cron")
    }

    fn label(&self) -> &'static str {
        "Cron"
    }

    fn icon(&self) -> &'static str {
        desktop_theme::icon_ids::SCHEDULE
    }

    fn order(&self) -> i32 {
        40
    }

    fn create(&self) -> Box<dyn ConfigPage> {
        Box::new(CronPage::default())
    }
}

struct CronPage {
    id: ConfigPageId,
    workspace_id: Option<WorkspaceId>,
    schedules: BTreeMap<ScheduleId, Schedule>,
    editing_schedule_id: Option<ScheduleId>,
    title: String,
    prompt: String,
    mode: InteractionMode,
    agent_definition_id: String,
    model_profile: String,
    model_selection: String,
    budget_usd: String,
    timing_kind: String,
    once_at: String,
    interval_every: String,
    interval_unit: String,
    daily_time: String,
    timezone: String,
}

impl Default for CronPage {
    fn default() -> Self {
        Self {
            id: ConfigPageId::from("cron"),
            workspace_id: None,
            schedules: BTreeMap::new(),
            editing_schedule_id: None,
            title: String::new(),
            prompt: String::new(),
            mode: InteractionMode::Execute,
            agent_definition_id: String::new(),
            model_profile: "logical/general".to_owned(),
            model_selection: String::new(),
            budget_usd: "5.00".to_owned(),
            timing_kind: "daily".to_owned(),
            once_at: String::new(),
            interval_every: "1".to_owned(),
            interval_unit: "hours".to_owned(),
            daily_time: "09:00".to_owned(),
            timezone: "America/New_York".to_owned(),
        }
    }
}

impl ConfigPage for CronPage {
    fn id(&self) -> &ConfigPageId {
        &self.id
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        self.workspace_id = state.selected_workspace_id.clone();
        self.schedules = state.schedules.clone();
        if self.agent_definition_id.is_empty() {
            self.agent_definition_id = state
                .agent_definitions
                .iter()
                .find(|value| value.status == "active")
                .and_then(|value| value.id.as_ref())
                .map(ToString::to_string)
                .unwrap_or_default();
        }
        let mut agent_options: Vec<_> = state
            .agent_definitions
            .iter()
            .filter(|value| value.status == "active")
            .filter_map(|value| {
                value
                    .id
                    .as_ref()
                    .map(|id| SelectOption::new(id.to_string(), value.title.clone()))
            })
            .collect();
        if agent_options.is_empty() {
            agent_options.push(SelectOption::new("__none__", "No active agent definitions"));
            self.agent_definition_id = "__none__".to_owned();
        } else if !agent_options
            .iter()
            .any(|option| option.value == self.agent_definition_id)
        {
            self.agent_definition_id = agent_options[0].value.clone();
        }
        let editor = UiNode::column(vec![
            field(
                "cron.title",
                "Schedule title",
                &self.title,
                "Morning research brief",
            ),
            field(
                "cron.prompt",
                "Prompt",
                &self.prompt,
                "Task for the selected agent",
            ),
            UiNode::row(vec![
                UiNode::select(
                    "cron.mode",
                    "Mode",
                    mode_value(&self.mode),
                    ["discuss", "plan", "execute", "review"]
                        .into_iter()
                        .map(|value| SelectOption::new(value, value))
                        .collect(),
                    "cron.mode",
                ),
                UiNode::select(
                    "cron.agent",
                    "Agent definition",
                    self.agent_definition_id.clone(),
                    agent_options,
                    "cron.agent",
                ),
            ]),
            UiNode::row(vec![
                field(
                    "cron.profile",
                    "Routing profile",
                    &self.model_profile,
                    "logical/general",
                ),
                field(
                    "cron.model",
                    "Exact model",
                    &self.model_selection,
                    "Automatic when empty",
                ),
                field("cron.budget", "Budget USD", &self.budget_usd, "5.00"),
            ]),
            UiNode::row(vec![
                UiNode::select(
                    "cron.kind",
                    "Schedule type",
                    self.timing_kind.clone(),
                    vec![
                        SelectOption::new("once", "Once"),
                        SelectOption::new("interval", "Every interval"),
                        SelectOption::new("daily", "Daily time"),
                    ],
                    "cron.kind",
                ),
                field(
                    "cron.once",
                    "Once at (RFC3339)",
                    &self.once_at,
                    "2026-08-11T09:00:00-04:00",
                ),
            ]),
            UiNode::row(vec![
                field("cron.interval_every", "Every", &self.interval_every, "1"),
                UiNode::select(
                    "cron.interval_unit",
                    "Interval unit",
                    self.interval_unit.clone(),
                    ["minutes", "hours", "days"]
                        .into_iter()
                        .map(|value| SelectOption::new(value, value))
                        .collect(),
                    "cron.interval_unit",
                ),
                field(
                    "cron.daily_time",
                    "Daily local time",
                    &self.daily_time,
                    "09:00",
                ),
                field(
                    "cron.timezone",
                    "IANA timezone",
                    &self.timezone,
                    "America/New_York",
                ),
            ]),
            submit_button(
                self.editing_schedule_id.is_some(),
                self.workspace_id.is_none()
                    || self.agent_definition_id == "__none__"
                    || self.title.trim().is_empty()
                    || self.prompt.trim().is_empty(),
            ),
        ]);
        let rows = state
            .schedules
            .values()
            .filter(|schedule| Some(&schedule.workspace_id) == self.workspace_id.as_ref())
            .map(|schedule| {
                let encoded = encode(schedule.id.as_str());
                UiNode::column(vec![
                    UiNode::row(vec![
                        UiNode::text(schedule.title.clone()),
                        UiNode::badge(
                            schedule.status.as_str(),
                            state_tone(schedule.status.as_str()),
                        ),
                        UiNode::badge(
                            if schedule.enabled {
                                "ENABLED"
                            } else {
                                "PAUSED"
                            },
                            if schedule.enabled {
                                BadgeTone::Success
                            } else {
                                BadgeTone::Warning
                            },
                        ),
                    ]),
                    UiNode::text(format!(
                        "{:?} · {:?} · next {}",
                        schedule.mode,
                        schedule.schedule,
                        schedule.next_run_at.as_deref().unwrap_or("not scheduled")
                    )),
                    UiNode::row(vec![
                        UiNode::button(
                            format!("cron.edit.{encoded}"),
                            "Edit",
                            format!("cron.edit:{encoded}"),
                        ),
                        UiNode::button(
                            format!("cron.toggle.{encoded}"),
                            if schedule.enabled { "Pause" } else { "Resume" },
                            format!("cron.toggle:{encoded}"),
                        ),
                        UiNode::button(
                            format!("cron.run.{encoded}"),
                            "Run now",
                            format!("cron.run:{encoded}"),
                        ),
                        UiNode::button(
                            format!("cron.archive.{encoded}"),
                            "Archive",
                            format!("cron.archive:{encoded}"),
                        ),
                    ]),
                ])
            })
            .collect();
        UiNode::column(vec![
            UiNode::panel(
                "config.cron.editor",
                if self.editing_schedule_id.is_some() {
                    "Edit schedule"
                } else {
                    "Schedule a run"
                },
                Some(
                    if self.editing_schedule_id.is_some() {
                        "Saving updates the existing durable schedule"
                    } else {
                        "The Python durable scheduler owns recurrence and dispatch"
                    }
                    .to_owned(),
                ),
                vec![editor],
            ),
            UiNode::list("config.cron.list", "Workspace schedules", rows),
        ])
        .with_id("config.cron")
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let (action, value) = event_parts(event)?;
        match action {
            "cron.title" => assign(&mut self.title, value),
            "cron.prompt" => assign(&mut self.prompt, value),
            "cron.mode" => {
                self.mode = parse_mode(value?);
                None
            }
            "cron.agent" => assign(&mut self.agent_definition_id, value),
            "cron.profile" => assign(&mut self.model_profile, value),
            "cron.model" => assign(&mut self.model_selection, value),
            "cron.budget" => assign(&mut self.budget_usd, value),
            "cron.kind" => assign(&mut self.timing_kind, value),
            "cron.once" => assign(&mut self.once_at, value),
            "cron.interval_every" => assign(&mut self.interval_every, value),
            "cron.interval_unit" => assign(&mut self.interval_unit, value),
            "cron.daily_time" => assign(&mut self.daily_time, value),
            "cron.timezone" => assign(&mut self.timezone, value),
            "cron.submit" => self.submit(),
            "cron.cancel_edit" => {
                self.reset_editor();
                None
            }
            _ if action.starts_with("cron.edit:") => {
                let id = ScheduleId::new(decode(action.trim_start_matches("cron.edit:")));
                let schedule = self.schedules.get(&id)?.clone();
                self.load_schedule(&schedule);
                None
            }
            _ if action.starts_with("cron.toggle:") => {
                let id = ScheduleId::new(decode(action.trim_start_matches("cron.toggle:")));
                Some(DesktopAction::SetScheduleEnabled {
                    enabled: !self.schedules.get(&id)?.enabled,
                    schedule_id: id,
                })
            }
            _ if action.starts_with("cron.run:") => Some(DesktopAction::RunScheduleNow {
                schedule_id: ScheduleId::new(decode(action.trim_start_matches("cron.run:"))),
            }),
            _ if action.starts_with("cron.archive:") => Some(DesktopAction::ArchiveSchedule {
                schedule_id: ScheduleId::new(decode(action.trim_start_matches("cron.archive:"))),
            }),
            _ => None,
        }
    }
}

impl CronPage {
    fn submit(&mut self) -> Option<DesktopAction> {
        let workspace_id = self.workspace_id.clone()?;
        let title = self.title.trim().to_owned();
        let prompt = self.prompt.trim().to_owned();
        if title.is_empty()
            || prompt.is_empty()
            || self.agent_definition_id.trim().is_empty()
            || self.agent_definition_id == "__none__"
        {
            return None;
        }
        let mode = self.mode.clone();
        let agent_definition_id = AgentDefinitionId::new(self.agent_definition_id.trim());
        let model_profile = self.model_profile.trim().to_owned();
        let model_selection = non_empty(&self.model_selection);
        let budget_usd = self.budget_usd.parse().unwrap_or(5.0);
        let schedule = self.timing();
        let action = if let Some(schedule_id) = self.editing_schedule_id.clone() {
            DesktopAction::UpdateSchedule {
                schedule_id,
                request: Box::new(UpdateSchedule {
                    title: Some(title),
                    prompt: Some(prompt),
                    mode: Some(mode),
                    agent_definition_id: Some(agent_definition_id),
                    model_profile: Some(model_profile),
                    model_selection: Some(model_selection),
                    budget_usd: Some(budget_usd),
                    enabled: None,
                    schedule: Some(schedule),
                }),
            }
        } else {
            DesktopAction::CreateSchedule {
                workspace_id,
                request: Box::new(CreateSchedule {
                    title,
                    prompt,
                    mode,
                    agent_definition_id,
                    model_profile,
                    model_selection,
                    budget_usd,
                    enabled: true,
                    schedule,
                }),
            }
        };
        self.reset_editor();
        Some(action)
    }

    fn load_schedule(&mut self, schedule: &Schedule) {
        self.editing_schedule_id = Some(schedule.id.clone());
        self.title.clone_from(&schedule.title);
        self.prompt.clone_from(&schedule.prompt);
        self.mode = schedule.mode.clone();
        self.agent_definition_id = schedule.agent_definition_id.to_string();
        self.model_profile.clone_from(&schedule.model_profile);
        self.model_selection = schedule.model_selection.clone().unwrap_or_default();
        self.budget_usd = format!("{:.2}", schedule.budget_usd);
        self.once_at.clear();
        self.interval_every = "1".to_owned();
        self.interval_unit = "hours".to_owned();
        self.daily_time = "09:00".to_owned();
        self.timezone = "America/New_York".to_owned();
        match &schedule.schedule {
            ScheduleTiming::Once { run_at } => {
                self.timing_kind = "once".to_owned();
                self.once_at.clone_from(run_at);
            }
            ScheduleTiming::Interval { every, unit, .. } => {
                self.timing_kind = "interval".to_owned();
                self.interval_every = every.to_string();
                self.interval_unit.clone_from(unit);
            }
            ScheduleTiming::Daily {
                local_time,
                timezone,
            } => {
                self.timing_kind = "daily".to_owned();
                self.daily_time.clone_from(local_time);
                self.timezone.clone_from(timezone);
            }
        }
    }

    fn reset_editor(&mut self) {
        self.editing_schedule_id = None;
        self.title.clear();
        self.prompt.clear();
        self.model_selection.clear();
    }

    fn timing(&self) -> ScheduleTiming {
        match self.timing_kind.as_str() {
            "once" => ScheduleTiming::Once {
                run_at: self.once_at.trim().to_owned(),
            },
            "interval" => ScheduleTiming::Interval {
                every: self.interval_every.parse().unwrap_or(1),
                unit: self.interval_unit.clone(),
                start_at: None,
            },
            _ => ScheduleTiming::Daily {
                local_time: self.daily_time.trim().to_owned(),
                timezone: self.timezone.trim().to_owned(),
            },
        }
    }
}

fn submit_button(editing: bool, disabled: bool) -> UiNode {
    let mut button = UiNode::button(
        "cron.submit",
        if editing {
            "Save schedule"
        } else {
            "Create enabled schedule"
        },
        "cron.submit",
    );
    if let UiNodeKind::Button {
        disabled: current, ..
    } = &mut button.kind
    {
        *current = disabled;
    }
    button.semantics.disabled = disabled;
    if editing {
        UiNode::row(vec![
            button,
            UiNode::button("cron.cancel_edit", "Cancel edit", "cron.cancel_edit"),
        ])
    } else {
        button
    }
}

fn field(id: &str, label: &str, value: &str, placeholder: &str) -> UiNode {
    UiNode::text_input(id, label, value, placeholder, id)
}

fn event_parts(event: &UiEvent) -> Option<(&str, Option<&str>)> {
    match event {
        UiEvent::Activated { action, .. } => Some((action.as_str(), None)),
        UiEvent::ValueChanged { action, value, .. }
        | UiEvent::Submitted { action, value, .. }
        | UiEvent::SelectionChanged { action, value, .. } => {
            Some((action.as_str(), Some(value.as_str())))
        }
        UiEvent::FocusChanged { .. } => None,
    }
}

fn assign(target: &mut String, value: Option<&str>) -> Option<DesktopAction> {
    *target = value.unwrap_or_default().to_owned();
    None
}

fn non_empty(value: &str) -> Option<String> {
    (!value.trim().is_empty()).then(|| value.trim().to_owned())
}

fn mode_value(mode: &InteractionMode) -> &'static str {
    match mode {
        InteractionMode::Discuss => "discuss",
        InteractionMode::Plan => "plan",
        InteractionMode::Execute => "execute",
        InteractionMode::Review => "review",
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

#[cfg(test)]
mod tests {
    use desktop_components::{UiActionId, UiId};

    use super::*;

    #[test]
    fn editing_a_schedule_emits_a_complete_update() {
        let schedule_id = ScheduleId::new("schedule_1");
        let workspace_id = WorkspaceId::new("workspace_1");
        let mut page = CronPage {
            workspace_id: Some(workspace_id),
            editing_schedule_id: Some(schedule_id.clone()),
            title: "Updated report".to_owned(),
            prompt: "Summarize production health".to_owned(),
            agent_definition_id: "agent_definition_1".to_owned(),
            model_profile: "logical/reasoning-large".to_owned(),
            model_selection: "local/model".to_owned(),
            budget_usd: "7.50".to_owned(),
            timing_kind: "interval".to_owned(),
            interval_every: "2".to_owned(),
            interval_unit: "hours".to_owned(),
            ..CronPage::default()
        };
        let action = page
            .handle_event(&UiEvent::Activated {
                source: UiId::from("cron.submit"),
                action: UiActionId::new("cron.submit"),
            })
            .expect("update action");
        match action {
            DesktopAction::UpdateSchedule {
                schedule_id: actual,
                request,
            } => {
                assert_eq!(actual, schedule_id);
                assert_eq!(request.title.as_deref(), Some("Updated report"));
                assert_eq!(
                    request.model_selection,
                    Some(Some("local/model".to_owned()))
                );
                assert_eq!(request.budget_usd, Some(7.5));
                assert_eq!(
                    request.schedule,
                    Some(ScheduleTiming::Interval {
                        every: 2,
                        unit: "hours".to_owned(),
                        start_at: None,
                    })
                );
            }
            other => panic!("unexpected action: {other:?}"),
        }
        assert!(page.editing_schedule_id.is_none());
    }
}
