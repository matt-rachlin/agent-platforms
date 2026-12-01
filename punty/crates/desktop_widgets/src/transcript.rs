use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

use desktop_api::{
    Approval, ApprovalChoice, ApprovalId, ApprovalScope, ArtifactId, DecideApproval,
};
use desktop_artifacts::{
    ApprovalCardState, ArtifactId as RenderArtifactId, ArtifactPreview, ArtifactRef,
    MessageContent, MessageRenderContext, MessageRenderNode, MessageRendererRegistry,
    PlanTaskContent, ToolCallState,
};
use desktop_components::{
    BadgeTone, ButtonVariant, ScrollAxis, SelectOption, UiBorder, UiFlexBasis, UiInsets, UiLength,
    UiNode, UiNodeKind, UiRole, UiSemantics, UiStyle,
};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{
    DesktopAction, DesktopReadModel, PendingAction, PendingState, ResourceClass, ResourceState,
    TranscriptEntry, TranscriptKind,
};
use desktop_theme::{BorderToken, ColorToken, RadiusToken, SpaceToken, TextStyleToken};

use crate::common::{TypedWidgetFactory, WidgetBehavior, empty_or_list, event_parts, state_tone};

const EVENT_WINDOW: usize = 120;

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<Transcript>::new(WidgetDescriptor {
        id: WidgetId::from("transcript"),
        title: "Canonical transcript",
        icon: desktop_theme::icon_ids::COMMAND,
        default_region: DockRegion::Center,
        min_size: LogicalSize {
            width: 480.0,
            height: 300.0,
        },
        preferred_size: LogicalSize {
            width: 980.0,
            height: 650.0,
        },
        singleton: false,
        capabilities: &[
            WidgetCapability::Selection,
            WidgetCapability::Search,
            WidgetCapability::Commands,
            WidgetCapability::Resize,
        ],
    }))
}

struct Transcript {
    renderers: MessageRendererRegistry,
    filter: TranscriptFilter,
    search: String,
    window_offset: usize,
    matching_count: usize,
    expanded_events: BTreeSet<String>,
    approval_scopes: BTreeMap<ApprovalId, ApprovalScope>,
    approval_comments: BTreeMap<ApprovalId, String>,
}

impl Default for Transcript {
    fn default() -> Self {
        Self {
            renderers: MessageRendererRegistry::with_safe_defaults(),
            filter: TranscriptFilter::All,
            search: String::new(),
            window_offset: 0,
            matching_count: 0,
            expanded_events: BTreeSet::new(),
            approval_scopes: BTreeMap::new(),
            approval_comments: BTreeMap::new(),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
enum TranscriptFilter {
    #[default]
    All,
    Messages,
    Tools,
    Approvals,
    Plans,
    System,
}

impl TranscriptFilter {
    fn accepts(self, kind: &TranscriptKind) -> bool {
        match self {
            Self::All => true,
            Self::Messages => matches!(
                kind,
                TranscriptKind::OperatorMessage | TranscriptKind::AgentMessage
            ),
            Self::Tools => matches!(kind, TranscriptKind::Tool | TranscriptKind::Execution),
            Self::Approvals => matches!(kind, TranscriptKind::Approval),
            Self::Plans => matches!(kind, TranscriptKind::Task),
            Self::System => matches!(
                kind,
                TranscriptKind::Agent
                    | TranscriptKind::Model
                    | TranscriptKind::Artifact
                    | TranscriptKind::File
                    | TranscriptKind::ContextOrMemory
                    | TranscriptKind::Run
                    | TranscriptKind::System
                    | TranscriptKind::Unknown
            ),
        }
    }

    const fn value(self) -> &'static str {
        match self {
            Self::All => "all",
            Self::Messages => "messages",
            Self::Tools => "tools",
            Self::Approvals => "approvals",
            Self::Plans => "plans",
            Self::System => "system",
        }
    }

    fn from_value(value: &str) -> Self {
        match value {
            "messages" => Self::Messages,
            "tools" => Self::Tools,
            "approvals" => Self::Approvals,
            "plans" => Self::Plans,
            "system" => Self::System,
            _ => Self::All,
        }
    }
}

impl WidgetBehavior for Transcript {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        let entries = state.transcript_for_selected_run();
        let matching = entries
            .iter()
            .filter(|entry| {
                self.filter.accepts(&entry.kind) && event_matches_search(entry, &self.search)
            })
            .collect::<Vec<_>>();
        self.matching_count = matching.len();
        let max_offset = matching.len().saturating_sub(1);
        self.window_offset = self.window_offset.min(max_offset);
        let end = matching.len().saturating_sub(self.window_offset);
        let start = end.saturating_sub(EVENT_WINDOW);
        let rows = matching[start..end]
            .iter()
            .map(|entry| {
                self.render_entry(
                    entry,
                    state,
                    self.expanded_events.contains(entry.event.event_id.as_str()),
                )
            })
            .collect::<Vec<_>>();
        let older = start;
        let newer = self.window_offset;

        let search = UiNode::text_input(
            "transcript.search",
            "Search canonical events",
            self.search.clone(),
            "Kind, actor, ID, message, or raw payload",
            "transcript.search",
        );
        let filter = UiNode::select(
            "transcript.filter",
            "Event filter",
            self.filter.value(),
            vec![
                SelectOption::new("all", "All events"),
                SelectOption::new("messages", "Messages"),
                SelectOption::new("tools", "Tools & execution"),
                SelectOption::new("approvals", "Approvals"),
                SelectOption::new("plans", "Plans & tasks"),
                SelectOption::new("system", "System & evidence"),
            ],
            "transcript.filter",
        );
        let clear = command_button(
            "transcript.clear",
            "Clear filters",
            "transcript.clear",
            self.search.is_empty() && self.filter == TranscriptFilter::All,
        );

        let mut fixed = vec![
            UiNode::column(vec![search, UiNode::row(vec![filter, clear])])
                .with_id("transcript.controls"),
        ];
        if let Some(notice) = transcript_resource_notice(state, entries.is_empty()) {
            fixed.push(notice);
        }
        if let Some(notice) = approval_resource_notice(state) {
            fixed.push(notice);
        }

        if let Some(failure) = &state.latest_dispatch_failure {
            fixed.push(dispatch_failure_card(failure));
        }

        let approvals = state
            .pending_approvals_for_selected_run()
            .into_iter()
            .map(|approval| self.render_approval(approval, state))
            .collect::<Vec<_>>();
        if !approvals.is_empty() {
            fixed.push(section_heading(
                "APPROVALS REQUIRING DECISION",
                approvals.len(),
                BadgeTone::Warning,
            ));
            fixed.push(intrinsic_list(UiNode::list(
                "transcript.approvals",
                "Approvals requiring operator decisions",
                approvals,
            )));
        }

        let pending = state
            .pending_actions
            .values()
            .map(operation_card)
            .collect::<Vec<_>>();
        if !pending.is_empty() {
            fixed.push(section_heading(
                "OPERATOR OPERATIONS",
                pending.len(),
                BadgeTone::Info,
            ));
            fixed.push(intrinsic_list(UiNode::list(
                "transcript.pending",
                "Pending and failed operator operations",
                pending,
            )));
        }

        let range = if rows.is_empty() {
            "No matching events".to_owned()
        } else {
            format!(
                "Showing events {}–{} of {} matching",
                start + 1,
                end,
                matching.len()
            )
        };
        let mut history_actions = vec![UiNode::text(format!(
            "{range} · {} canonical total",
            entries.len()
        ))];
        if older > 0 {
            history_actions.push(UiNode::button(
                "transcript.older",
                format!("{} older", older.min(EVENT_WINDOW)),
                "transcript.older",
            ));
            history_actions.push(UiNode::button(
                "transcript.oldest",
                "Oldest page",
                "transcript.oldest",
            ));
        }
        if newer > 0 {
            history_actions.push(UiNode::button(
                "transcript.newer",
                format!("{} newer", newer.min(EVENT_WINDOW)),
                "transcript.newer",
            ));
            history_actions.push(UiNode::button(
                "transcript.newest",
                "Newest page",
                "transcript.newest",
            ));
        }
        fixed.push(UiNode::row(history_actions).with_id("transcript.history-access"));
        let empty = if state.selected_run_id.is_none() {
            "Select a run to inspect its canonical event history"
        } else if entries.is_empty() {
            "No canonical events have been projected for this run"
        } else {
            "No canonical events match the current search and filter"
        };
        let events = intrinsic_list(empty_or_list(
            "transcript.rows",
            "Canonical event transcript",
            empty,
            rows,
        ));
        for node in &mut fixed {
            pin_intrinsic(node);
        }
        let body = UiNode::column(vec![events]).with_id("transcript.body");
        fixed.push(UiNode::scroll(ScrollAxis::Vertical, body));
        UiNode::panel(
            "widget.transcript",
            "Canonical transcript",
            Some(format!(
                "{} canonical events · complete history",
                entries.len()
            )),
            fixed,
        )
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        match action {
            "transcript.search" => {
                self.search = value.unwrap_or_default().to_owned();
                self.window_offset = 0;
                return None;
            }
            "transcript.filter" => {
                self.filter = TranscriptFilter::from_value(value.unwrap_or_default());
                self.window_offset = 0;
                return None;
            }
            "transcript.clear" => {
                self.search.clear();
                self.filter = TranscriptFilter::All;
                self.window_offset = 0;
                return None;
            }
            "transcript.older" => {
                self.window_offset = self.window_offset.saturating_add(EVENT_WINDOW);
                return None;
            }
            "transcript.oldest" => {
                self.window_offset = self.matching_count.saturating_sub(EVENT_WINDOW);
                return None;
            }
            "transcript.newer" => {
                self.window_offset = self.window_offset.saturating_sub(EVENT_WINDOW);
                return None;
            }
            "transcript.newest" => {
                self.window_offset = 0;
                return None;
            }
            _ => {}
        }
        if let Some(id) = action.strip_prefix("transcript.details:") {
            if !self.expanded_events.remove(id) {
                self.expanded_events.insert(id.to_owned());
            }
            return None;
        }
        if let Some(id) = action.strip_prefix("approval.scope:") {
            self.approval_scopes.insert(
                ApprovalId::new(id),
                scope_from_value(value.unwrap_or_default()),
            );
            return None;
        }
        if let Some(id) = action.strip_prefix("approval.comment:") {
            self.approval_comments
                .insert(ApprovalId::new(id), value.unwrap_or_default().to_owned());
            return None;
        }
        if let Some(id) = action.strip_prefix("approval.approve:") {
            return Some(self.decision(id, ApprovalChoice::Approve));
        }
        if let Some(id) = action.strip_prefix("approval.deny:") {
            return Some(self.decision(id, ApprovalChoice::Deny));
        }
        action
            .strip_prefix("artifact.open:")
            .map(|id| DesktopAction::OpenArtifact {
                artifact_id: ArtifactId::new(id),
            })
    }
}

impl Transcript {
    fn render_entry(
        &self,
        entry: &TranscriptEntry,
        state: &DesktopReadModel,
        expanded: bool,
    ) -> UiNode {
        let content = event_content(entry, state);
        let rendered = match self
            .renderers
            .render(&content, &MessageRenderContext::default())
        {
            Ok(rendered) => render_node(
                &entry.event.event_id.to_string(),
                entry.event.occurred_at.as_str(),
                event_heading(entry, state),
                event_accent(&entry.kind),
                rendered.node,
            ),
            Err(error) => UiNode::panel(
                format!("event.{}", entry.event.event_id),
                entry.event.event_kind.as_str(),
                Some(entry.event.occurred_at.clone()),
                vec![
                    UiNode::badge("RENDER FALLBACK", BadgeTone::Danger),
                    UiNode::text(error.to_string()),
                    UiNode::text(render_payload(&entry.event.payload)),
                ],
            ),
        };
        enrich_event_card(rendered, entry, expanded)
    }

    fn render_approval(&self, approval: &Approval, state: &DesktopReadModel) -> UiNode {
        let scope = self
            .approval_scopes
            .get(&approval.id)
            .cloned()
            .unwrap_or(ApprovalScope::Once);
        let comment = self
            .approval_comments
            .get(&approval.id)
            .cloned()
            .unwrap_or_default();
        let locked = decision_in_flight(state, &approval.id);
        let mut detail = vec![
            UiNode::row(vec![
                UiNode::badge(approval.kind.to_uppercase(), BadgeTone::Warning),
                UiNode::text(approval.title.clone()),
            ]),
            UiNode::text(approval.summary.clone()),
        ];
        if !approval.details.is_empty() {
            detail.push(code_text(pretty_object(&approval.details)));
        }
        detail.extend([
            UiNode::row(vec![
                UiNode::badge("SCOPE", BadgeTone::Neutral),
                UiNode::select(
                    format!("approval.scope.{}", approval.id),
                    "Approval scope",
                    scope_value(&scope),
                    vec![
                        SelectOption::new("once", "This operation only"),
                        SelectOption::new("run", "This run"),
                        SelectOption::new("workspace", "This workspace"),
                    ],
                    format!("approval.scope:{}", approval.id),
                ),
            ]),
            UiNode::text_input(
                format!("approval.comment.{}", approval.id),
                "Decision comment (optional)",
                comment,
                "Reason, constraint, or audit note",
                format!("approval.comment:{}", approval.id),
            ),
            UiNode::row(vec![
                approval_button(
                    &format!("approval.approve.{}", approval.id),
                    if locked {
                        "Decision pending"
                    } else {
                        "Approve with scope"
                    },
                    &format!("approval.approve:{}", approval.id),
                    locked,
                    ButtonVariant::Primary,
                ),
                approval_button(
                    &format!("approval.deny.{}", approval.id),
                    "Deny",
                    &format!("approval.deny:{}", approval.id),
                    locked,
                    ButtonVariant::Danger,
                ),
            ]),
        ]);
        surface_card(
            format!("approval.queue.{}", approval.id),
            "Pending operator approval",
            detail,
            ColorToken::AccentOrange,
        )
    }

    fn decision(&self, id: &str, choice: ApprovalChoice) -> DesktopAction {
        let approval_id = ApprovalId::new(id);
        let comment = self
            .approval_comments
            .get(&approval_id)
            .map(|value| value.trim())
            .filter(|value| !value.is_empty())
            .map(str::to_owned);
        DesktopAction::DecideApproval {
            approval_id: approval_id.clone(),
            request: DecideApproval {
                decision: choice,
                comment,
                scope: self
                    .approval_scopes
                    .get(&approval_id)
                    .cloned()
                    .unwrap_or(ApprovalScope::Once),
            },
        }
    }
}

fn event_matches_search(entry: &TranscriptEntry, query: &str) -> bool {
    let query = query.trim().to_lowercase();
    if query.is_empty() {
        return true;
    }
    let event = &entry.event;
    [
        event.event_id.as_str(),
        event.event_kind.as_str(),
        event.actor.kind.as_str(),
        event.actor.id.as_str(),
        event.aggregate.kind.as_str(),
        event.aggregate.id.as_str(),
        event.correlation_id.as_str(),
        event.causation_id.as_deref().unwrap_or_default(),
    ]
    .into_iter()
    .any(|value| value.to_lowercase().contains(&query))
        || serde_json::to_string(&event.payload)
            .is_ok_and(|value| value.to_lowercase().contains(&query))
        || serde_json::to_string(&event.metadata)
            .is_ok_and(|value| value.to_lowercase().contains(&query))
}

fn intrinsic_list(mut node: UiNode) -> UiNode {
    pin_intrinsic(&mut node);
    node
}

fn pin_intrinsic(node: &mut UiNode) {
    node.style.flex_basis = UiFlexBasis::Auto;
    node.style.grow = 0;
    node.style.shrink = Some(0);
}

fn transcript_resource_notice(state: &DesktopReadModel, empty: bool) -> Option<UiNode> {
    if state.selected_run_id.is_none() {
        return Some(status_card(
            "transcript.no-run",
            "NO RUN SELECTED",
            "Select or create a run to inspect its canonical history.",
            BadgeTone::Neutral,
            ColorToken::BorderSoft,
        ));
    }
    match state.resource_state(ResourceClass::CanonicalEvents) {
        Some(ResourceState::Loading) => Some(status_card(
            "transcript.loading",
            "LOADING EVENTS",
            if empty {
                "Fetching the canonical snapshot and stream cursor."
            } else {
                "Refreshing canonical events; existing evidence remains visible."
            },
            BadgeTone::Info,
            ColorToken::AccentBlue,
        )),
        Some(ResourceState::Unavailable { reason }) => Some(status_card(
            "transcript.unavailable",
            "EVENTS UNAVAILABLE",
            reason,
            BadgeTone::Warning,
            ColorToken::AccentOrange,
        )),
        Some(ResourceState::Failed { reason }) => Some(status_card(
            "transcript.failed",
            "EVENT LOAD FAILED",
            reason,
            BadgeTone::Danger,
            ColorToken::AccentRed,
        )),
        Some(ResourceState::Stale { reason }) => Some(status_card(
            "transcript.stale",
            "EVENT VIEW STALE",
            reason,
            BadgeTone::Warning,
            ColorToken::AccentOrange,
        )),
        Some(ResourceState::Ready) | None => None,
    }
}

fn approval_resource_notice(state: &DesktopReadModel) -> Option<UiNode> {
    state.selected_run_id.as_ref()?;
    match state.resource_state(ResourceClass::Approvals) {
        Some(ResourceState::Loading) => Some(status_card(
            "transcript.approvals-loading",
            "LOADING APPROVALS",
            "Refreshing the authoritative approval queue.",
            BadgeTone::Info,
            ColorToken::AccentBlue,
        )),
        Some(ResourceState::Unavailable { reason }) => Some(status_card(
            "transcript.approvals-unavailable",
            "APPROVAL QUEUE UNAVAILABLE",
            reason,
            BadgeTone::Warning,
            ColorToken::AccentOrange,
        )),
        Some(ResourceState::Failed { reason }) => Some(status_card(
            "transcript.approvals-failed",
            "APPROVAL LOAD FAILED",
            reason,
            BadgeTone::Danger,
            ColorToken::AccentRed,
        )),
        Some(ResourceState::Stale { reason }) => Some(status_card(
            "transcript.approvals-stale",
            "APPROVAL QUEUE STALE",
            reason,
            BadgeTone::Warning,
            ColorToken::AccentOrange,
        )),
        Some(ResourceState::Ready) | None => None,
    }
}

fn dispatch_failure_card(failure: &desktop_state::DispatchFailure) -> UiNode {
    let mut children = vec![
        UiNode::row(vec![
            UiNode::badge("DISPATCH FAILED", BadgeTone::Danger),
            UiNode::text(failure.operation.label()),
        ]),
        UiNode::text(failure.reason.clone()),
    ];
    if let Some(target) = &failure.operation.target {
        children.push(UiNode::text(format!("Target · {target}")));
    }
    surface_card(
        "transcript.latest-dispatch-failure",
        "Latest action dispatch failure",
        children,
        ColorToken::AccentRed,
    )
}

fn operation_card(pending: &PendingAction) -> UiNode {
    let (state_label, state_tone, explanation) = match &pending.state {
        PendingState::Dispatching => (
            "DISPATCHING",
            BadgeTone::Info,
            "Sending the command to the control plane.",
        ),
        PendingState::AwaitingCanonicalEvent => (
            "AWAITING EVENT",
            BadgeTone::Warning,
            "Accepted; waiting for canonical event evidence.",
        ),
        PendingState::Failed { .. } => (
            "FAILED",
            BadgeTone::Danger,
            "The command did not reach canonical completion.",
        ),
    };
    let mut children = vec![
        UiNode::row(vec![
            UiNode::badge(state_label, state_tone),
            UiNode::text(pending.operation.label()),
        ]),
        UiNode::text(explanation),
    ];
    if let Some(target) = &pending.operation.target {
        children.push(UiNode::text(format!("Target · {target}")));
    }
    if let Some(detail) = pending_action_detail(&pending.action) {
        children.push(UiNode::text(detail));
    }
    if let Some(reason) = pending.failure_reason() {
        children.push(UiNode::text(format!("Failure · {reason}")));
    }
    children.push(UiNode::text(format!("Operation ID · {}", pending.id)));
    surface_card(
        format!("operation.{}", pending.id),
        pending.operation.label(),
        children,
        if matches!(pending.state, PendingState::Failed { .. }) {
            ColorToken::AccentRed
        } else {
            ColorToken::AccentBlue
        },
    )
}

fn pending_action_detail(action: &DesktopAction) -> Option<String> {
    match action {
        DesktopAction::SendMessage { request, .. } => Some(format!(
            "Turn · {:?} · addressed to {}",
            request.mode,
            request
                .addressed_agent_id
                .as_ref()
                .map_or("active agent", desktop_api::AgentInstanceId::as_str)
        )),
        DesktopAction::DecideApproval { request, .. } => Some(format!(
            "Decision · {:?} · scope {:?}",
            request.decision, request.scope
        )),
        DesktopAction::CreateTask { request, .. } => Some(format!("Task · {}", request.title)),
        DesktopAction::UpdateInference {
            model_profile,
            model_selection,
            ..
        } => Some(format!(
            "Route · {model_profile} · {}",
            model_selection.as_deref().unwrap_or("automatic model")
        )),
        DesktopAction::UpdateTurnPreferences { mode, .. } => Some(format!(
            "Turn preferences · {}",
            mode.as_ref()
                .map_or("native thinking or route override", |value| match value {
                    desktop_api::InteractionMode::Discuss => "discuss",
                    desktop_api::InteractionMode::Plan => "plan",
                    desktop_api::InteractionMode::Execute => "execute",
                    desktop_api::InteractionMode::Review => "review",
                })
        )),
        _ => None,
    }
}

fn enrich_event_card(mut card: UiNode, entry: &TranscriptEntry, expanded: bool) -> UiNode {
    let event = &entry.event;
    let mut footer = UiNode::row(vec![
        UiNode::badge(format!("SEQ {}", event.sequence), BadgeTone::Neutral),
        UiNode::badge(event.event_kind.as_str(), BadgeTone::Auxiliary),
        UiNode::button(
            format!("event.details.{}", event.event_id),
            if expanded {
                "Hide evidence"
            } else {
                "Event evidence"
            },
            format!("transcript.details:{}", event.event_id),
        ),
    ]);
    footer.style.padding = UiInsets::symmetric(SpaceToken::Xs, SpaceToken::Sm);
    footer.style.width = UiLength::Fill;

    let mut children = vec![card, footer];
    if expanded {
        children.push(event_evidence(entry));
    }
    card = UiNode::column(children).with_id(format!("event.envelope.{}", event.event_id));
    card.style.width = UiLength::Fill;
    card.style.min_width = Some(0);
    card
}

fn event_evidence(entry: &TranscriptEntry) -> UiNode {
    let event = &entry.event;
    let mut nodes = vec![
        UiNode::row(vec![
            UiNode::badge(format!("SEQ {}", event.sequence), BadgeTone::Neutral),
            UiNode::badge(
                format!("GLOBAL {}", event.global_sequence),
                BadgeTone::Neutral,
            ),
            UiNode::badge(format!("V{}", event.event_version), BadgeTone::Neutral),
        ]),
        UiNode::text(format!("Event ID · {}", event.event_id)),
        UiNode::text(format!(
            "Actor · {} / {} · Aggregate · {} / {}",
            event.actor.kind, event.actor.id, event.aggregate.kind, event.aggregate.id
        )),
        UiNode::text(format!(
            "Correlation · {} · Causation · {}",
            event.correlation_id,
            event.causation_id.as_deref().unwrap_or("none")
        )),
        UiNode::text(format!("Hash · {}", event.event_hash)),
        UiNode::text("RAW PAYLOAD"),
        code_text(pretty_object(&event.payload)),
    ];
    if !event.metadata.is_empty() {
        nodes.extend([
            UiNode::text("EVENT METADATA"),
            code_text(pretty_object(&event.metadata)),
        ]);
    }
    if !event.extra.is_empty() {
        nodes.extend([
            UiNode::text("ADDITIVE ENVELOPE FIELDS"),
            code_text(pretty_object(&event.extra)),
        ]);
    }
    surface_card(
        format!("event.evidence.{}", event.event_id),
        "Canonical event evidence",
        nodes,
        ColorToken::BorderSoft,
    )
}

fn decision_in_flight(state: &DesktopReadModel, approval_id: &ApprovalId) -> bool {
    state.pending_actions.values().any(|pending| {
        matches!(pending.action, DesktopAction::DecideApproval { approval_id: ref id, .. } if id == approval_id)
            && !matches!(pending.state, PendingState::Failed { .. })
    })
}

fn scope_value(scope: &ApprovalScope) -> &'static str {
    match scope {
        ApprovalScope::Once => "once",
        ApprovalScope::Run => "run",
        ApprovalScope::Workspace => "workspace",
    }
}

fn scope_from_value(value: &str) -> ApprovalScope {
    match value {
        "run" => ApprovalScope::Run,
        "workspace" => ApprovalScope::Workspace,
        _ => ApprovalScope::Once,
    }
}

fn section_heading(label: &str, count: usize, tone: BadgeTone) -> UiNode {
    UiNode::row(vec![
        UiNode::text(label),
        UiNode::badge(count.to_string(), tone),
    ])
}

fn status_card(
    id: impl Into<String>,
    label: &str,
    detail: &str,
    tone: BadgeTone,
    accent: ColorToken,
) -> UiNode {
    surface_card(
        id,
        label,
        vec![UiNode::badge(label, tone), UiNode::text(detail.to_owned())],
        accent,
    )
}

fn surface_card(
    id: impl Into<String>,
    label: &str,
    children: Vec<UiNode>,
    accent: ColorToken,
) -> UiNode {
    let mut card = UiNode::column(children).with_id(id.into());
    card.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(UiBorder {
            width: BorderToken::Hairline,
            color: accent,
        }),
        radius: RadiusToken::Subtle,
        padding: UiInsets::all(SpaceToken::Sm),
        gap: SpaceToken::Xs,
        width: UiLength::Fill,
        min_width: Some(0),
        ..UiStyle::default()
    };
    card.semantics = UiSemantics {
        role: UiRole::Region,
        label: Some(label.to_owned()),
        ..UiSemantics::default()
    };
    card
}

fn pretty_object(value: &desktop_api::JsonObject) -> String {
    serde_json::to_string_pretty(value)
        .unwrap_or_else(|_| "{\"error\":\"unrenderable object\"}".to_owned())
}

fn code_text(value: String) -> UiNode {
    UiNode::text(value).with_style(UiStyle {
        text_style: Some(TextStyleToken::Code),
        width: UiLength::Fill,
        min_width: Some(0),
        ..UiStyle::default()
    })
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

fn approval_button(
    id: &str,
    label: &str,
    action: &str,
    disabled: bool,
    variant: ButtonVariant,
) -> UiNode {
    let mut button = command_button(id, label, action, disabled);
    if let UiNodeKind::Button {
        variant: current, ..
    } = &mut button.kind
    {
        *current = variant;
    }
    button
}

fn event_heading(entry: &TranscriptEntry, state: &DesktopReadModel) -> String {
    match entry.kind {
        TranscriptKind::OperatorMessage => "USER".to_owned(),
        TranscriptKind::AgentMessage | TranscriptKind::Agent => entry
            .event
            .agent_instance_id
            .as_ref()
            .and_then(|id| state.agents.get(id))
            .map(|agent| agent.title.to_uppercase())
            .unwrap_or_else(|| entry.event.actor.id.to_uppercase()),
        TranscriptKind::Tool | TranscriptKind::Execution => format!(
            "TOOL / {}",
            entry
                .event
                .payload
                .get("tool_name")
                .and_then(serde_json::Value::as_str)
                .unwrap_or(entry.event.event_kind.as_str())
        )
        .to_uppercase(),
        TranscriptKind::Approval => "OPERATOR APPROVAL".to_owned(),
        TranscriptKind::Task => "SYSTEM / PLAN".to_owned(),
        TranscriptKind::Artifact => "ARTIFACT".to_owned(),
        _ => entry.event.event_kind.to_string().to_uppercase(),
    }
}

fn event_accent(kind: &TranscriptKind) -> ColorToken {
    match kind {
        TranscriptKind::OperatorMessage => ColorToken::AccentBlue,
        TranscriptKind::AgentMessage | TranscriptKind::Agent => ColorToken::AccentRed,
        TranscriptKind::Task => ColorToken::AccentYellow,
        TranscriptKind::Approval => ColorToken::AccentOrange,
        TranscriptKind::Artifact => ColorToken::AccentViolet,
        TranscriptKind::Tool | TranscriptKind::Execution => ColorToken::PanelControl,
        _ => ColorToken::AccentYellow,
    }
}

fn event_content(entry: &TranscriptEntry, state: &DesktopReadModel) -> MessageContent {
    let event = &entry.event;
    let summary = payload_text(&event.payload).unwrap_or_else(|| event.event_kind.to_string());
    match entry.kind {
        TranscriptKind::OperatorMessage | TranscriptKind::AgentMessage => {
            MessageContent::Markdown { source: summary }
        }
        TranscriptKind::Tool | TranscriptKind::Execution => MessageContent::Tool {
            tool_name: event
                .payload
                .get("tool_name")
                .and_then(serde_json::Value::as_str)
                .unwrap_or(event.event_kind.as_str())
                .to_owned(),
            invocation_id: event
                .payload
                .get("tool_call_id")
                .or_else(|| event.payload.get("execution_id"))
                .and_then(serde_json::Value::as_str)
                .map(str::to_owned),
            state: tool_state(event.event_kind.as_str()),
            summary,
            detail: Some(render_payload(&event.payload)),
        },
        TranscriptKind::Approval => {
            let approval_id = event
                .payload
                .get("id")
                .or_else(|| event.payload.get("approval_id"))
                .and_then(serde_json::Value::as_str)
                .unwrap_or(event.aggregate.id.as_str());
            let approval = state.approvals.get(&ApprovalId::new(approval_id));
            MessageContent::Approval {
                approval_id: approval_id.to_owned(),
                title: approval
                    .map(|value| value.title.clone())
                    .unwrap_or_else(|| "Operator approval".to_owned()),
                summary: approval
                    .map(|value| value.summary.clone())
                    .unwrap_or(summary),
                state: approval_state(
                    approval
                        .map(|value| value.state.as_str())
                        .unwrap_or("pending"),
                ),
                requested_scope: Some("once".to_owned()),
            }
        }
        TranscriptKind::Task => MessageContent::Plan {
            title: event.event_kind.to_string(),
            summary: Some(summary),
            tasks: state
                .tasks
                .values()
                .filter(|task| event.run_id.as_ref() == Some(&task.run_id))
                .map(|task| PlanTaskContent {
                    id: Some(task.id.to_string()),
                    title: task.title.clone(),
                    state: task.state.to_string(),
                    assignee: task
                        .assignee_agent_instance_id
                        .as_ref()
                        .map(ToString::to_string),
                })
                .collect(),
        },
        TranscriptKind::Artifact => {
            artifact_content(event, state).unwrap_or_else(|| MessageContent::AgentEvent {
                event_kind: event.event_kind.to_string(),
                agent_id: event.agent_instance_id.as_ref().map(ToString::to_string),
                agent_name: None,
                state: None,
                summary,
            })
        }
        TranscriptKind::Agent => MessageContent::AgentEvent {
            event_kind: event.event_kind.to_string(),
            agent_id: event.agent_instance_id.as_ref().map(ToString::to_string),
            agent_name: event
                .agent_instance_id
                .as_ref()
                .and_then(|id| state.agents.get(id))
                .map(|agent| agent.title.clone()),
            state: event
                .agent_instance_id
                .as_ref()
                .and_then(|id| state.agents.get(id))
                .map(|agent| agent.state.to_string()),
            summary,
        },
        TranscriptKind::Unknown => MessageContent::Unknown {
            media_type: None,
            raw: serde_json::to_value(&event.payload).unwrap_or(serde_json::Value::Null),
        },
        _ => MessageContent::Text {
            text: format!("{} · {summary}", event.event_kind),
        },
    }
}

fn artifact_content(
    event: &desktop_api::EventEnvelope,
    state: &DesktopReadModel,
) -> Option<MessageContent> {
    let id = event
        .payload
        .get("id")
        .or_else(|| event.payload.get("artifact_id"))
        .and_then(serde_json::Value::as_str)?;
    let artifact = state.artifacts.get(&ArtifactId::new(id))?;
    let reference = ArtifactRef {
        id: RenderArtifactId::new(artifact.id.to_string()),
        name: artifact.name.clone(),
        media_type: artifact.media_type.clone(),
        sha256: artifact.sha256.clone(),
        size_bytes: artifact.size_bytes,
        metadata: artifact.metadata.clone(),
    };
    Some(if artifact.media_type == "text/html" {
        MessageContent::HtmlArtifact {
            artifact: reference,
            title: artifact.name.clone(),
        }
    } else if artifact.media_type.starts_with("image/") {
        MessageContent::Image {
            artifact: reference,
            alt: artifact.name.clone(),
            width: None,
            height: None,
        }
    } else {
        MessageContent::File {
            artifact: reference,
            display_name: artifact.name.clone(),
        }
    })
}

fn payload_text(payload: &desktop_api::JsonObject) -> Option<String> {
    for key in ["content", "message", "summary", "text", "title", "status"] {
        if let Some(value) = payload.get(key).and_then(serde_json::Value::as_str) {
            return Some(value.to_owned());
        }
    }
    (!payload.is_empty()).then(|| render_payload(payload))
}

fn render_payload(payload: &desktop_api::JsonObject) -> String {
    serde_json::to_string(payload)
        .unwrap_or_else(|_| "{\"error\":\"unrenderable payload\"}".to_owned())
}

fn tool_state(kind: &str) -> ToolCallState {
    if kind.ends_with("failed") || kind.ends_with("denied") {
        ToolCallState::Failed
    } else if kind.ends_with("completed") {
        ToolCallState::Completed
    } else if kind.contains("approval") {
        ToolCallState::WaitingApproval
    } else if kind.ends_with("cancelled") {
        ToolCallState::Cancelled
    } else {
        ToolCallState::Running
    }
}

fn approval_state(state: &str) -> ApprovalCardState {
    match state {
        "pending" => ApprovalCardState::Pending,
        "approved" => ApprovalCardState::Approved,
        "denied" => ApprovalCardState::Denied,
        "expired" => ApprovalCardState::Expired,
        other => ApprovalCardState::Unknown(other.to_owned()),
    }
}

fn render_node(
    id: &str,
    occurred_at: &str,
    heading: String,
    accent: ColorToken,
    node: MessageRenderNode,
) -> UiNode {
    let body = match node {
        MessageRenderNode::PlainText { text }
        | MessageRenderNode::MarkdownDocument { source: text, .. } => vec![UiNode::text(text)],
        MessageRenderNode::CodeBlock {
            language,
            code,
            filename,
        } => vec![
            UiNode::badge(language.as_deref().unwrap_or("code"), BadgeTone::Info),
            UiNode::text(filename.unwrap_or_default()),
            UiNode::text(code),
        ],
        MessageRenderNode::ToolCard {
            tool_name,
            state,
            summary,
            detail,
            ..
        } => vec![
            UiNode::row(vec![
                UiNode::badge(tool_name, BadgeTone::Info),
                UiNode::badge(format!("{state:?}"), BadgeTone::Neutral),
            ]),
            UiNode::text(summary),
            UiNode::text(detail.unwrap_or_default()),
        ],
        MessageRenderNode::ApprovalCard {
            approval_id,
            title,
            summary,
            state,
            ..
        } => {
            let pending = state == ApprovalCardState::Pending;
            let mut actions = Vec::new();
            if pending {
                actions.push(approval_button(
                    &format!("event.{id}.approval.approve.{approval_id}"),
                    "Approve once",
                    &format!("approval.approve:{approval_id}"),
                    false,
                    ButtonVariant::Primary,
                ));
                actions.push(approval_button(
                    &format!("event.{id}.approval.deny.{approval_id}"),
                    "Deny",
                    &format!("approval.deny:{approval_id}"),
                    false,
                    ButtonVariant::Danger,
                ));
            }
            vec![
                UiNode::row(vec![
                    UiNode::badge(
                        format!("{state:?}"),
                        state_tone(&format!("{state:?}").to_lowercase()),
                    ),
                    UiNode::text(title),
                ]),
                UiNode::text(summary),
                UiNode::row(actions),
            ]
        }
        MessageRenderNode::PlanCard {
            title,
            summary,
            tasks,
        } => {
            let mut nodes = vec![
                UiNode::text(title),
                UiNode::text(summary.unwrap_or_default()),
            ];
            nodes.extend(tasks.into_iter().map(|task| {
                UiNode::row(vec![
                    UiNode::badge(task.state.clone(), state_tone(&task.state)),
                    UiNode::text(task.title),
                ])
            }));
            nodes
        }
        MessageRenderNode::AgentEventCard {
            event_kind,
            agent_name,
            state,
            summary,
            ..
        } => vec![
            UiNode::row(vec![
                UiNode::badge(event_kind, BadgeTone::Auxiliary),
                UiNode::text(agent_name.unwrap_or_default()),
                UiNode::badge(
                    state.clone().unwrap_or_else(|| "event".to_owned()),
                    state_tone(state.as_deref().unwrap_or("event")),
                ),
            ]),
            UiNode::text(summary),
        ],
        MessageRenderNode::ImageCard { artifact, alt, .. }
        | MessageRenderNode::FileCard {
            artifact,
            display_name: alt,
        } => vec![
            UiNode::badge(artifact.media_type.clone(), BadgeTone::Info),
            UiNode::text(format!("{} · {} bytes", alt, artifact.size_bytes)),
            UiNode::button(
                format!("event.{id}.artifact.open.{}", artifact.id.0),
                "Open artifact",
                format!("artifact.open:{}", artifact.id.0),
            ),
        ],
        MessageRenderNode::ArtifactCard { title, preview } => {
            let artifact_id = preview.artifact().id.0.clone();
            let explanation = match &preview {
                ArtifactPreview::InertHtml { explanation, .. }
                | ArtifactPreview::Unavailable { explanation, .. } => explanation.clone(),
                _ => "Native safe artifact preview".to_owned(),
            };
            vec![
                UiNode::row(vec![
                    UiNode::badge("HTML ARTIFACT", BadgeTone::Warning),
                    UiNode::text(title),
                ]),
                UiNode::text(explanation),
                UiNode::button(
                    format!("event.{id}.artifact.open.{artifact_id}"),
                    "Inspect artifact state",
                    format!("artifact.open:{artifact_id}"),
                ),
            ]
        }
        MessageRenderNode::UnknownCard {
            media_type,
            raw,
            explanation,
        } => vec![
            UiNode::badge(
                media_type.unwrap_or_else(|| "unknown".to_owned()),
                BadgeTone::Warning,
            ),
            UiNode::text(explanation),
            UiNode::text(raw.to_string()),
        ],
    };
    let mut header = UiNode::row(vec![
        UiNode::text(heading),
        UiNode::text(occurred_at.to_owned()),
    ]);
    header.style = UiStyle {
        background: Some(accent),
        foreground: Some(if accent == ColorToken::PanelControl {
            ColorToken::TextPrimaryLight
        } else {
            ColorToken::TextPrimaryDark
        }),
        padding: UiInsets::symmetric(SpaceToken::Xs, SpaceToken::Sm),
        gap: SpaceToken::Sm,
        width: UiLength::Fill,
        ..UiStyle::default()
    };
    let mut content = UiNode::column(body);
    content.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        padding: UiInsets::all(SpaceToken::Md),
        gap: SpaceToken::Sm,
        width: UiLength::Fill,
        ..UiStyle::default()
    };
    UiNode {
        id: Some(format!("event.{id}").into()),
        kind: desktop_components::UiNodeKind::Column {
            children: vec![header, content],
        },
        style: UiStyle {
            background: Some(ColorToken::Paper),
            foreground: Some(ColorToken::TextPrimaryDark),
            border: Some(UiBorder {
                width: BorderToken::Panel,
                color: ColorToken::Border,
            }),
            radius: RadiusToken::Square,
            width: UiLength::Fill,
            min_width: Some(0),
            ..UiStyle::default()
        },
        semantics: UiSemantics {
            role: UiRole::Region,
            label: Some("Transcript event".to_owned()),
            ..UiSemantics::default()
        },
    }
}

#[cfg(test)]
mod tests {
    use desktop_api::{
        Actor, AggregateRef, ApprovalState, EventEnvelope, EventId, EventKind, JsonObject, RunId,
        WorkspaceId,
    };
    use desktop_components::{UiActionId, UiEvent, UiId};
    use desktop_state::{ActionId, PendingAction, PendingState};

    use super::*;

    fn event(sequence: u64, kind: &str, summary: &str) -> TranscriptEntry {
        TranscriptEntry::from_event(EventEnvelope {
            event_id: EventId::new(format!("event-{sequence:03}")),
            event_kind: EventKind::new(kind),
            event_version: 1,
            sequence,
            global_sequence: sequence,
            occurred_at: format!("2026-08-10T12:00:{:02}Z", sequence % 60),
            workspace_id: WorkspaceId::new("workspace-1"),
            run_id: Some(RunId::new("run-1")),
            turn_id: None,
            task_id: None,
            agent_instance_id: None,
            aggregate: AggregateRef {
                kind: "run".to_owned(),
                id: "run-1".to_owned(),
                extra: JsonObject::new(),
            },
            actor: Actor {
                kind: "system".to_owned(),
                id: "test-fixture".to_owned(),
                extra: JsonObject::new(),
            },
            correlation_id: format!("correlation-{sequence}"),
            causation_id: None,
            payload: JsonObject::from([(
                "summary".to_owned(),
                serde_json::Value::String(summary.to_owned()),
            )]),
            metadata: JsonObject::from([(
                "source".to_owned(),
                serde_json::Value::String("test".to_owned()),
            )]),
            previous_hash: None,
            event_hash: format!("hash-{sequence}"),
            extra: JsonObject::new(),
        })
    }

    fn activated(instance: &WidgetInstanceId, action: &str) -> UiEvent {
        UiEvent::Activated {
            source: UiId::from(action),
            action: UiActionId::new(format!("{action}::{}", instance.0)),
        }
    }

    fn changed(instance: &WidgetInstanceId, action: &str, value: &str) -> UiEvent {
        UiEvent::ValueChanged {
            source: UiId::from(action),
            action: UiActionId::new(format!("{action}::{}", instance.0)),
            value: value.to_owned(),
        }
    }

    fn visit(node: &UiNode, callback: &mut impl FnMut(&UiNode)) {
        callback(node);
        match &node.kind {
            UiNodeKind::Row { children } | UiNodeKind::Column { children } => {
                for child in children {
                    visit(child, callback);
                }
            }
            UiNodeKind::Panel {
                header_actions,
                children,
                ..
            } => {
                for child in header_actions.iter().chain(children) {
                    visit(child, callback);
                }
            }
            UiNodeKind::List { items } => {
                for child in items {
                    visit(child, callback);
                }
            }
            UiNodeKind::Scroll { child, .. } => visit(child, callback),
            _ => {}
        }
    }

    fn has_id(tree: &UiNode, id: &str) -> bool {
        let mut found = false;
        visit(tree, &mut |node| {
            found |= node.id.as_ref().is_some_and(|value| value.0 == id);
        });
        found
    }

    fn count_scrolls(tree: &UiNode) -> usize {
        let mut count = 0;
        visit(tree, &mut |node| {
            count += usize::from(matches!(node.kind, UiNodeKind::Scroll { .. }));
        });
        count
    }

    fn count_event_envelopes(tree: &UiNode) -> usize {
        let mut count = 0;
        visit(tree, &mut |node| {
            count += usize::from(
                node.id
                    .as_ref()
                    .is_some_and(|id| id.0.starts_with("event.envelope.")),
            );
        });
        count
    }

    #[test]
    fn complete_history_is_reachable_in_bounded_pages_through_one_scroll_owner() {
        let run_id = RunId::new("run-1");
        let mut state = DesktopReadModel {
            selected_run_id: Some(run_id.clone()),
            ..DesktopReadModel::default()
        };
        state.transcripts.insert(
            run_id,
            (1..=145)
                .map(|sequence| event(sequence, "system.notice", &format!("event {sequence}")))
                .collect(),
        );
        let instance = WidgetInstanceId::from("transcript-test");
        let mut widget = Transcript::default();

        let initial = widget.render(&instance, &state);
        assert_eq!(initial.validate(), Ok(()));
        assert_eq!(count_scrolls(&initial), 1);
        assert_eq!(count_event_envelopes(&initial), EVENT_WINDOW);
        assert!(!has_id(&initial, "event.envelope.event-001"));

        assert!(
            widget
                .handle_event(&instance, &activated(&instance, "transcript.oldest"))
                .is_none()
        );
        let complete = widget.render(&instance, &state);
        assert_eq!(count_event_envelopes(&complete), EVENT_WINDOW);
        assert!(has_id(&complete, "event.envelope.event-001"));
        assert!(!has_id(&complete, "event.envelope.event-145"));
    }

    #[test]
    fn search_reads_events_outside_the_initial_window() {
        let run_id = RunId::new("run-1");
        let mut state = DesktopReadModel {
            selected_run_id: Some(run_id.clone()),
            ..DesktopReadModel::default()
        };
        state.transcripts.insert(
            run_id,
            (1..=130)
                .map(|sequence| {
                    event(
                        sequence,
                        "system.notice",
                        if sequence == 1 {
                            "buried needle"
                        } else {
                            "routine"
                        },
                    )
                })
                .collect(),
        );
        let instance = WidgetInstanceId::from("transcript-test");
        let mut widget = Transcript::default();
        widget.handle_event(
            &instance,
            &changed(&instance, "transcript.search", "buried needle"),
        );
        let tree = widget.render(&instance, &state);
        assert_eq!(count_event_envelopes(&tree), 1);
        assert!(has_id(&tree, "event.envelope.event-001"));
    }

    #[test]
    fn approval_scope_and_comment_are_emitted_without_losing_audit_intent() {
        let instance = WidgetInstanceId::from("transcript-test");
        let mut widget = Transcript::default();
        widget.handle_event(
            &instance,
            &changed(&instance, "approval.scope:approval-1", "workspace"),
        );
        widget.handle_event(
            &instance,
            &changed(
                &instance,
                "approval.comment:approval-1",
                "  Allow the signed release job  ",
            ),
        );
        let action = widget
            .handle_event(
                &instance,
                &activated(&instance, "approval.approve:approval-1"),
            )
            .expect("approval action");
        assert_eq!(
            action,
            DesktopAction::DecideApproval {
                approval_id: ApprovalId::new("approval-1"),
                request: DecideApproval {
                    decision: ApprovalChoice::Approve,
                    comment: Some("Allow the signed release job".to_owned()),
                    scope: ApprovalScope::Workspace,
                },
            }
        );
    }

    #[test]
    fn pending_approval_is_reachable_even_without_a_transcript_event() {
        let run_id = RunId::new("run-1");
        let approval = Approval {
            id: ApprovalId::new("approval-1"),
            workspace_id: WorkspaceId::new("workspace-1"),
            run_id: run_id.clone(),
            state: ApprovalState::new("pending"),
            kind: "network".to_owned(),
            title: "Allow network access".to_owned(),
            summary: "Connect to the package registry".to_owned(),
            details: JsonObject::new(),
            created_at: "2026-08-10T12:00:00Z".to_owned(),
            decided_at: None,
            decision_comment: None,
            extra: JsonObject::new(),
        };
        let mut state = DesktopReadModel {
            selected_run_id: Some(run_id),
            ..DesktopReadModel::default()
        };
        state.approvals.insert(approval.id.clone(), approval);
        let tree = Transcript::default().render(&WidgetInstanceId::from("test"), &state);
        assert!(has_id(&tree, "approval.queue.approval-1"));
        assert!(has_id(&tree, "approval.comment.approval-1"));
        assert_eq!(count_scrolls(&tree), 1);
    }

    #[test]
    fn expanded_evidence_contains_canonical_payload_and_metadata() {
        let entry = event(7, "system.notice", "inspect me");
        let evidence = event_evidence(&entry);
        let mut text = Vec::new();
        visit(&evidence, &mut |node| {
            if let UiNodeKind::Text { text: value } = &node.kind {
                text.push(value.clone());
            }
        });
        let joined = text.join("\n");
        assert!(joined.contains("inspect me"));
        assert!(joined.contains("EVENT METADATA"));
        assert!(joined.contains("test"));
    }

    #[test]
    fn failed_operations_render_the_safe_identity_stage_and_reason() {
        let run_id = RunId::new("run-1");
        let action = DesktopAction::CancelRun {
            run_id: run_id.clone(),
        };
        let action_id = ActionId::new("action-1");
        let mut state = DesktopReadModel {
            selected_run_id: Some(run_id),
            ..DesktopReadModel::default()
        };
        state.pending_actions.insert(
            action_id.clone(),
            PendingAction {
                id: action_id,
                operation: action.operation_identity(),
                action,
                state: PendingState::Failed {
                    reason: "run already completed".to_owned(),
                },
            },
        );
        let tree = Transcript::default().render(&WidgetInstanceId::from("test"), &state);
        assert!(has_id(&tree, "operation.action-1"));
        let mut text = Vec::new();
        visit(&tree, &mut |node| {
            if let UiNodeKind::Text { text: value } = &node.kind {
                text.push(value.clone());
            }
        });
        let joined = text.join("\n");
        assert!(joined.contains("Cancel run"));
        assert!(joined.contains("run already completed"));
    }
}
