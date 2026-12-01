use std::collections::BTreeMap;
use std::sync::Arc;

use desktop_api::{AgentInstanceId, RunId, SendMessage, new_idempotency_key};
use desktop_components::{BadgeTone, UiBorder, UiInsets, UiLength, UiNode, UiNodeKind, UiStyle};
use desktop_shell::{
    CommandDescriptor, DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory,
    WidgetId, WidgetInstanceId,
};
use desktop_state::{
    ActionId, ConnectionState, DesktopAction, DesktopReadModel, InferencePreferences,
    PendingAction, PendingState,
};
use desktop_theme::{BorderToken, ColorToken, SpaceToken};
use serde_json::{Value, json};

use crate::common::{TypedWidgetFactory, WidgetBehavior, event_parts};

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<Composer>::new(WidgetDescriptor {
        id: WidgetId::from("composer"),
        title: "Message composer",
        icon: desktop_theme::icon_ids::SEND,
        default_region: DockRegion::Center,
        min_size: LogicalSize {
            width: 430.0,
            height: 110.0,
        },
        preferred_size: LogicalSize {
            width: 980.0,
            height: 165.0,
        },
        singleton: false,
        capabilities: &[WidgetCapability::Commands, WidgetCapability::Resize],
    }))
}

struct Composer {
    draft: String,
    drafts_by_run: BTreeMap<String, String>,
    initialized_run: bool,
    run_id: Option<RunId>,
    preferences: InferencePreferences,
    address_selection: String,
    addressed_agent: Option<AgentInstanceId>,
    can_compose: bool,
    send_locked: bool,
    submissions: BTreeMap<String, PendingSubmission>,
    last_send_failure: Option<String>,
    history: Vec<String>,
    history_cursor: Option<usize>,
    history_scratch: String,
    observed_sequence: u64,
}

#[derive(Clone)]
struct PendingSubmission {
    draft: String,
    action_id: Option<ActionId>,
    after_sequence: u64,
}

impl Default for Composer {
    fn default() -> Self {
        Self {
            draft: String::new(),
            drafts_by_run: BTreeMap::new(),
            initialized_run: false,
            run_id: None,
            preferences: InferencePreferences::default(),
            address_selection: "__active__".to_owned(),
            addressed_agent: None,
            can_compose: false,
            send_locked: false,
            submissions: BTreeMap::new(),
            last_send_failure: None,
            history: Vec::new(),
            history_cursor: None,
            history_scratch: String::new(),
            observed_sequence: 0,
        }
    }
}

impl WidgetBehavior for Composer {
    fn restore(persisted: Option<Value>) -> Self {
        let mut composer = Self::default();
        if let Some(persisted) = persisted {
            composer.draft = persisted
                .get("draft")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_owned();
            composer.drafts_by_run = persisted
                .get("drafts_by_run")
                .cloned()
                .and_then(|value| serde_json::from_value(value).ok())
                .unwrap_or_default();
            composer.history = persisted
                .get("history")
                .cloned()
                .and_then(|value| serde_json::from_value(value).ok())
                .unwrap_or_default();
            composer.address_selection = persisted
                .get("address_selection")
                .and_then(Value::as_str)
                .filter(|value| !value.trim().is_empty())
                .unwrap_or("__active__")
                .to_owned();
        }
        composer
    }

    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.sync_run(state.selected_run_id.clone());
        self.reconcile_submissions(state);
        self.observed_sequence = state
            .transcript_for_selected_run()
            .last()
            .map_or(0, |entry| entry.event.sequence);
        self.preferences = state.inference_preferences_for_selected_run();
        self.can_compose = state.selected_run().is_some_and(|run| {
            !run.state.is_terminal() && run.state.as_str() != "cancel_requested"
        });
        self.addressed_agent = resolve_address(state, &self.address_selection);
        let run_key = draft_key(self.run_id.as_ref());
        self.send_locked = self.submissions.contains_key(&run_key)
            || active_send_action(state, self.run_id.as_ref()).is_some();

        let mut input = UiNode::composer(
            "composer.input",
            "Message active agent",
            self.draft.clone(),
            "Ask, plan, build, research, or review…",
            "composer.changed",
            "composer.send",
        );
        if let UiNodeKind::TextInput { disabled, .. } = &mut input.kind {
            *disabled = !self.can_compose;
        }
        input.semantics.disabled = !self.can_compose;
        let send_disabled = !self.can_compose || self.send_locked || self.draft.trim().is_empty();
        let send = command_button(
            "composer.send.button",
            if self.send_locked {
                "Sending…"
            } else {
                "Send"
            },
            "composer.send",
            send_disabled,
        );

        let agents = state
            .agents_for_selected_run()
            .into_iter()
            .collect::<Vec<_>>();
        let active_label = state.selected_agent().map_or_else(
            || "Run routing · no active agent".to_owned(),
            |agent| format!("Active · {}", agent.title),
        );
        let mut address_options = vec![desktop_components::SelectOption::new(
            "__active__",
            active_label,
        )];
        address_options.extend(agents.iter().map(|agent| {
            desktop_components::SelectOption::new(
                agent.id.to_string(),
                format!("{} · {}", agent.title, agent.state),
            )
        }));
        if self.address_selection != "__active__"
            && !address_options
                .iter()
                .any(|option| option.value == self.address_selection)
        {
            self.address_selection = "__active__".to_owned();
            self.addressed_agent = state.selected_agent().map(|agent| agent.id.clone());
        }
        let address = UiNode::select(
            "composer.address",
            "Message recipient",
            self.address_selection.clone(),
            address_options,
            "composer.address",
        );
        let context_status = if let Some(reason) = &self.last_send_failure {
            UiNode::row(vec![
                UiNode::badge("MESSAGE NOT SENT", BadgeTone::Danger),
                UiNode::text(format!("Draft preserved · {reason}")),
            ])
            .with_id("composer.send-failure")
        } else if !self.can_compose {
            composer_status(state)
        } else {
            UiNode::row(vec![
                UiNode::badge(format!("{:?}", self.preferences.mode), BadgeTone::Info),
                UiNode::badge(
                    self.preferences
                        .reasoning_effort
                        .as_ref()
                        .map(|value| format!("Thinking: {value:?}"))
                        .unwrap_or_else(|| "Thinking: Auto".to_owned()),
                    BadgeTone::Neutral,
                ),
                UiNode::text("Enter sends · Shift+Enter adds a line"),
                if self.send_locked {
                    UiNode::badge("WAITING FOR CANONICAL EVENT", BadgeTone::Warning)
                } else {
                    UiNode::badge("READY", BadgeTone::Success)
                },
            ])
        };
        let context = UiNode::column(vec![
            UiNode::row(vec![UiNode::badge("TO", BadgeTone::Root), address]),
            context_status,
        ]);
        let can_previous =
            !self.history.is_empty() && self.history_cursor.is_none_or(|index| index > 0);
        let can_next = self.history_cursor.is_some();
        let mut actions = vec![
            command_button(
                "composer.history.previous",
                "Previous message",
                "composer.history.previous",
                !can_previous,
            ),
            command_button(
                "composer.history.next",
                "Next draft",
                "composer.history.next",
                !can_next,
            ),
            send,
        ];
        if self.can_compose {
            actions.push(UiNode::button(
                "composer.cancel",
                "Cancel run",
                "composer.cancel",
            ));
        }
        let children = vec![context, input, UiNode::row(actions)];
        let mut composer = UiNode::column(children);
        composer.id = Some("widget.composer".into());
        composer.style = UiStyle {
            background: Some(ColorToken::Frame),
            foreground: Some(ColorToken::TextPrimaryLight),
            border: Some(UiBorder {
                width: BorderToken::Panel,
                color: ColorToken::Border,
            }),
            padding: UiInsets::all(SpaceToken::Xs),
            gap: SpaceToken::Xs,
            width: UiLength::Fill,
            height: UiLength::Fill,
            min_width: Some(0),
            min_height: Some(0),
            ..UiStyle::default()
        };
        composer
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        match action {
            "composer.changed" => {
                self.draft = value.unwrap_or_default().to_owned();
                self.save_current_draft();
                self.history_cursor = None;
                self.history_scratch.clear();
                None
            }
            "composer.address" => {
                self.address_selection = value.unwrap_or("__active__").to_owned();
                None
            }
            "composer.history.previous" => {
                self.history_previous();
                None
            }
            "composer.history.next" => {
                self.history_next();
                None
            }
            "composer.send" => {
                if let Some(value) = value {
                    self.draft = value.to_owned();
                    self.save_current_draft();
                }
                let content = self.draft.trim().to_owned();
                if !self.can_compose || self.send_locked || content.is_empty() {
                    return None;
                }
                let run_id = self.run_id.clone()?;
                self.remember_history(&content);
                self.submissions.insert(
                    draft_key(Some(&run_id)),
                    PendingSubmission {
                        draft: self.draft.clone(),
                        action_id: None,
                        after_sequence: self.observed_sequence,
                    },
                );
                self.send_locked = true;
                self.last_send_failure = None;
                Some(DesktopAction::SendMessage {
                    run_id,
                    request: SendMessage {
                        idempotency_key: new_idempotency_key(),
                        content,
                        mode: self.preferences.mode.clone(),
                        addressed_agent_id: self.addressed_agent.clone(),
                        model_profile_override: self.preferences.model_profile_override.clone(),
                        reasoning_effort: self.preferences.reasoning_effort.clone(),
                    },
                })
            }
            "composer.cancel" => Some(DesktopAction::CancelRun {
                run_id: self.run_id.clone()?,
            }),
            _ => None,
        }
    }

    fn save_state(&self) -> Value {
        json!({
            "draft": self.draft,
            "drafts_by_run": self.drafts_by_run,
            "history": self.history,
            "address_selection": self.address_selection,
        })
    }

    fn commands(&self) -> Vec<CommandDescriptor> {
        vec![CommandDescriptor {
            id: "composer.focus".to_owned(),
            label: "Focus message composer".to_owned(),
            shortcut: Some("Ctrl+L".to_owned()),
        }]
    }
}

impl Composer {
    fn sync_run(&mut self, next: Option<RunId>) {
        if !self.initialized_run {
            self.run_id = next;
            let key = draft_key(self.run_id.as_ref());
            if let Some(saved) = self.drafts_by_run.get(&key) {
                self.draft = saved.clone();
            } else {
                self.drafts_by_run.insert(key, self.draft.clone());
            }
            self.initialized_run = true;
            return;
        }
        if self.run_id == next {
            return;
        }
        self.save_current_draft();
        self.run_id = next;
        self.draft = self
            .drafts_by_run
            .get(&draft_key(self.run_id.as_ref()))
            .cloned()
            .unwrap_or_default();
        self.address_selection = "__active__".to_owned();
        self.addressed_agent = None;
        self.history_cursor = None;
        self.history_scratch.clear();
        self.observed_sequence = 0;
    }

    fn save_current_draft(&mut self) {
        self.drafts_by_run
            .insert(draft_key(self.run_id.as_ref()), self.draft.clone());
    }

    fn reconcile_submissions(&mut self, state: &DesktopReadModel) {
        let keys = self.submissions.keys().cloned().collect::<Vec<_>>();
        for key in keys {
            let Some(submission) = self.submissions.get(&key).cloned() else {
                continue;
            };
            let outcome = if let Some(action_id) = &submission.action_id {
                match state
                    .pending_actions
                    .get(action_id)
                    .map(|value| &value.state)
                {
                    Some(PendingState::Dispatching | PendingState::AwaitingCanonicalEvent) => {
                        SubmissionOutcome::Pending
                    }
                    Some(PendingState::Failed { reason }) => {
                        SubmissionOutcome::Failed(reason.clone())
                    }
                    None => SubmissionOutcome::Confirmed,
                }
            } else if let Some(pending) = active_send_action_for_key(state, &key) {
                SubmissionOutcome::Observed(pending.id.clone())
            } else if canonical_sequence(state, &key) > submission.after_sequence {
                // The effect coordinator uses the same authoritative cursor advance to
                // reconcile a successfully accepted send.
                SubmissionOutcome::Confirmed
            } else {
                SubmissionOutcome::Pending
            };
            match outcome {
                SubmissionOutcome::Observed(action_id) => {
                    if let Some(value) = self.submissions.get_mut(&key) {
                        value.action_id = Some(action_id);
                    }
                }
                SubmissionOutcome::Failed(reason) => {
                    self.last_send_failure = Some(reason);
                    self.submissions.remove(&key);
                }
                SubmissionOutcome::Confirmed => {
                    if self
                        .drafts_by_run
                        .get(&key)
                        .is_some_and(|draft| draft == &submission.draft)
                    {
                        self.drafts_by_run.insert(key.clone(), String::new());
                    }
                    if key == draft_key(self.run_id.as_ref()) && self.draft == submission.draft {
                        self.draft.clear();
                    }
                    self.submissions.remove(&key);
                    self.last_send_failure = None;
                }
                SubmissionOutcome::Pending => {}
            }
        }
        self.send_locked = self
            .submissions
            .contains_key(&draft_key(self.run_id.as_ref()))
            || active_send_action(state, self.run_id.as_ref()).is_some();
    }

    fn remember_history(&mut self, content: &str) {
        if self.history.last().is_none_or(|last| last != content) {
            self.history.push(content.to_owned());
            const MAX_HISTORY: usize = 40;
            if self.history.len() > MAX_HISTORY {
                self.history.drain(..self.history.len() - MAX_HISTORY);
            }
        }
        self.history_cursor = None;
        self.history_scratch.clear();
    }

    fn history_previous(&mut self) {
        if self.history.is_empty() {
            return;
        }
        let index = match self.history_cursor {
            None => {
                self.history_scratch = self.draft.clone();
                self.history.len() - 1
            }
            Some(0) => return,
            Some(index) => index - 1,
        };
        self.history_cursor = Some(index);
        self.draft = self.history[index].clone();
        self.save_current_draft();
    }

    fn history_next(&mut self) {
        let Some(index) = self.history_cursor else {
            return;
        };
        if index + 1 < self.history.len() {
            self.history_cursor = Some(index + 1);
            self.draft = self.history[index + 1].clone();
        } else {
            self.history_cursor = None;
            self.draft = std::mem::take(&mut self.history_scratch);
        }
        self.save_current_draft();
    }
}

enum SubmissionOutcome {
    Pending,
    Observed(ActionId),
    Confirmed,
    Failed(String),
}

fn draft_key(run_id: Option<&RunId>) -> String {
    run_id.map_or_else(|| "__no_run__".to_owned(), ToString::to_string)
}

fn canonical_sequence(state: &DesktopReadModel, run_key: &str) -> u64 {
    state
        .transcripts
        .get(&RunId::new(run_key))
        .and_then(|entries| entries.last())
        .map_or(0, |entry| entry.event.sequence)
}

fn active_send_action<'a>(
    state: &'a DesktopReadModel,
    run_id: Option<&RunId>,
) -> Option<&'a PendingAction> {
    active_send_action_for_key(state, &draft_key(run_id))
}

fn active_send_action_for_key<'a>(
    state: &'a DesktopReadModel,
    run_key: &str,
) -> Option<&'a PendingAction> {
    state.pending_actions.values().find(|pending| {
        matches!(
            &pending.action,
            DesktopAction::SendMessage { run_id, .. } if run_id.as_str() == run_key
        ) && !matches!(pending.state, PendingState::Failed { .. })
    })
}

fn resolve_address(state: &DesktopReadModel, selection: &str) -> Option<AgentInstanceId> {
    if selection == "__active__" {
        return state.selected_agent().map(|agent| agent.id.clone());
    }
    state
        .agents_for_selected_run()
        .into_iter()
        .find(|agent| agent.id.as_str() == selection)
        .map(|agent| agent.id.clone())
}

fn composer_status(state: &DesktopReadModel) -> UiNode {
    let (label, detail, tone) = if state.selected_run_id.is_none() {
        (
            "NO RUN SELECTED",
            "Select or create a run before composing a message.".to_owned(),
            BadgeTone::Neutral,
        )
    } else if let Some(run) = state.selected_run() {
        (
            "RUN NOT ACCEPTING MESSAGES",
            format!("Run state · {}", run.state),
            if run.state.as_str() == "failed" {
                BadgeTone::Danger
            } else {
                BadgeTone::Warning
            },
        )
    } else {
        (
            "RUN DATA UNAVAILABLE",
            connection_detail(&state.connection),
            BadgeTone::Danger,
        )
    };
    let mut node = UiNode::row(vec![UiNode::badge(label, tone), UiNode::text(detail)])
        .with_id("composer.status");
    node.style.width = UiLength::Fill;
    node
}

fn connection_detail(connection: &ConnectionState) -> String {
    match connection {
        ConnectionState::Offline => "Desktop is offline.".to_owned(),
        ConnectionState::Connecting => "Connecting to the control plane.".to_owned(),
        ConnectionState::Reconnecting { attempt, .. } => {
            format!("Reconnecting to the event stream · attempt {attempt}")
        }
        ConnectionState::Stale { reason, .. } | ConnectionState::Failed { reason } => {
            reason.clone()
        }
        ConnectionState::Connected { .. } => "Selected run could not be loaded.".to_owned(),
    }
}

fn command_button(id: &str, label: &str, action: &str, disabled: bool) -> UiNode {
    let mut button = UiNode::button(id, label, action);
    if let UiNodeKind::Button {
        disabled: current, ..
    } = &mut button.kind
    {
        *current = disabled;
    }
    button.semantics.disabled = disabled;
    button
}

#[cfg(test)]
mod tests {
    use desktop_components::{UiActionId, UiEvent, UiId};
    use desktop_state::{PendingAction, PendingState};

    use super::*;

    fn activated(instance: &WidgetInstanceId, action: &str) -> UiEvent {
        UiEvent::Activated {
            source: UiId::from(action),
            action: UiActionId::new(format!("{action}::{}", instance.0)),
        }
    }

    #[test]
    fn send_preserves_the_draft_and_rejects_duplicate_activation() {
        let instance = WidgetInstanceId::from("composer-test");
        let run_id = RunId::new("run-1");
        let mut composer = Composer {
            draft: "Ship with evidence".to_owned(),
            run_id: Some(run_id.clone()),
            initialized_run: true,
            can_compose: true,
            ..Composer::default()
        };

        let action = composer
            .handle_event(&instance, &activated(&instance, "composer.send"))
            .expect("send action");
        assert!(matches!(
            action,
            DesktopAction::SendMessage {
                request: SendMessage { ref content, .. },
                ..
            } if content == "Ship with evidence"
        ));
        assert_eq!(composer.draft, "Ship with evidence");
        assert!(composer.send_locked);
        assert!(
            composer
                .handle_event(&instance, &activated(&instance, "composer.send"))
                .is_none()
        );
    }

    #[test]
    fn failed_send_unlocks_and_keeps_the_exact_draft() {
        let instance = WidgetInstanceId::from("composer-test");
        let run_id = RunId::new("run-1");
        let mut composer = Composer {
            draft: "Do not lose this".to_owned(),
            run_id: Some(run_id.clone()),
            initialized_run: true,
            can_compose: true,
            ..Composer::default()
        };
        let action = composer
            .handle_event(&instance, &activated(&instance, "composer.send"))
            .expect("send action");
        let action_id = ActionId::new("action-1");
        let operation = action.operation_identity();
        let mut state = DesktopReadModel::default();
        state.pending_actions.insert(
            action_id.clone(),
            PendingAction {
                id: action_id.clone(),
                operation,
                action,
                state: PendingState::Dispatching,
            },
        );
        composer.reconcile_submissions(&state);
        assert_eq!(
            composer
                .submissions
                .get("run-1")
                .and_then(|submission| submission.action_id.as_ref()),
            Some(&action_id)
        );

        state.pending_actions.get_mut(&action_id).unwrap().state = PendingState::Failed {
            reason: "backend refused the turn".to_owned(),
        };
        composer.reconcile_submissions(&state);
        assert_eq!(composer.draft, "Do not lose this");
        assert!(!composer.submissions.contains_key("run-1"));
        assert_eq!(
            composer.last_send_failure.as_deref(),
            Some("backend refused the turn")
        );
    }

    #[test]
    fn drafts_are_preserved_independently_when_switching_runs() {
        let mut composer = Composer::default();
        composer.sync_run(Some(RunId::new("run-1")));
        composer.draft = "draft one".to_owned();
        composer.save_current_draft();
        composer.sync_run(Some(RunId::new("run-2")));
        assert!(composer.draft.is_empty());
        composer.draft = "draft two".to_owned();
        composer.save_current_draft();
        composer.sync_run(Some(RunId::new("run-1")));
        assert_eq!(composer.draft, "draft one");
        composer.sync_run(Some(RunId::new("run-2")));
        assert_eq!(composer.draft, "draft two");
    }

    #[test]
    fn history_navigation_returns_to_the_unsent_scratch_draft() {
        let mut composer = Composer {
            draft: "current scratch".to_owned(),
            history: vec!["first".to_owned(), "second".to_owned()],
            ..Composer::default()
        };
        composer.history_previous();
        assert_eq!(composer.draft, "second");
        composer.history_previous();
        assert_eq!(composer.draft, "first");
        composer.history_next();
        assert_eq!(composer.draft, "second");
        composer.history_next();
        assert_eq!(composer.draft, "current scratch");
    }

    #[test]
    fn persisted_state_round_trips_history_addressing_and_drafts() {
        let composer = Composer {
            draft: "persist me".to_owned(),
            drafts_by_run: BTreeMap::from([("run-1".to_owned(), "run draft".to_owned())]),
            address_selection: "agent-2".to_owned(),
            history: vec!["prior turn".to_owned()],
            ..Composer::default()
        };
        let restored = Composer::restore(Some(composer.save_state()));
        assert_eq!(restored.draft, "persist me");
        assert_eq!(restored.drafts_by_run["run-1"], "run draft");
        assert_eq!(restored.address_selection, "agent-2");
        assert_eq!(restored.history, vec!["prior turn"]);
    }
}
