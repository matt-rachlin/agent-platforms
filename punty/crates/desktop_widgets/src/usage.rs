use std::sync::Arc;

use desktop_components::{BadgeTone, UiBorder, UiInsets, UiLength, UiNode, UiStyle};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{ConnectionState, DesktopAction, DesktopReadModel};
use desktop_theme::{BorderToken, ColorToken, RadiusToken, SpaceToken, TextStyleToken};

use crate::common::{TypedWidgetFactory, WidgetBehavior, state_tone};

pub(crate) fn meters_factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<UsageMeters>::new(descriptor(
        "usage-meters",
        "Usage & context",
    )))
}

pub(crate) fn activity_factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<ActivityIndicator>::new(descriptor(
        "activity-indicator",
        "Activity",
    )))
}

fn descriptor(id: &str, title: &'static str) -> WidgetDescriptor {
    WidgetDescriptor {
        id: WidgetId::from(id),
        title,
        icon: desktop_theme::icon_ids::COMMAND,
        default_region: DockRegion::Left,
        min_size: LogicalSize {
            width: 210.0,
            height: 90.0,
        },
        preferred_size: LogicalSize {
            width: 340.0,
            height: 150.0,
        },
        singleton: false,
        capabilities: &[WidgetCapability::Resize, WidgetCapability::Collapse],
    }
}

#[derive(Default)]
struct UsageMeters;

impl WidgetBehavior for UsageMeters {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        let run = state.selected_run();
        let (spend_detail, spend_percent) = run.map_or_else(
            || ("No run selected".to_owned(), 0),
            |run| {
                let percent = if run.budget_usd > 0.0 {
                    (run.spent_usd / run.budget_usd * 100.0).clamp(0.0, 100.0)
                } else {
                    0.0
                };
                (
                    format!("${:.2} / ${:.2}", run.spent_usd, run.budget_usd),
                    percent.round() as u8,
                )
            },
        );
        let (context_detail, context_percent) = state
            .selected_agent()
            .and_then(|agent| {
                state
                    .contexts
                    .values()
                    .filter(|manifest| manifest.agent_instance_id == agent.id)
                    .max_by_key(|manifest| manifest.created_at.as_str())
            })
            .map_or_else(
                || ("Awaiting first model request".to_owned(), 0),
                |manifest| {
                    let percent = manifest
                        .total_estimated_tokens
                        .saturating_mul(100)
                        .checked_div(manifest.max_input_tokens)
                        .unwrap_or(0)
                        .min(100) as u8;
                    (
                        format!(
                            "{} / {} tokens",
                            manifest.total_estimated_tokens, manifest.max_input_tokens
                        ),
                        percent,
                    )
                },
            );
        UiNode::panel(
            "widget.usage",
            "Usage & context",
            Some("Measured backend facts".to_owned()),
            vec![
                meter(
                    "Run budget",
                    &spend_detail,
                    spend_percent,
                    ColorToken::AccentYellow,
                ),
                meter(
                    "Context",
                    &context_detail,
                    context_percent,
                    ColorToken::AccentBlue,
                ),
                UiNode::row(vec![
                    UiNode::badge(format!("{} routes", state.models.len()), BadgeTone::Info),
                    UiNode::badge("Provider quotas unavailable", BadgeTone::Neutral),
                ]),
            ],
        )
    }

    fn handle_event(
        &mut self,
        _instance: &WidgetInstanceId,
        _event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        None
    }
}

fn meter(label: &str, detail: &str, percent: u8, accent: ColorToken) -> UiNode {
    let mut label_row = UiNode::row(vec![UiNode::text(label), UiNode::text(detail)]);
    label_row.style.main_axis_alignment = desktop_components::MainAxisAlignment::SpaceBetween;
    label_row.style.gap = SpaceToken::Sm;

    let fill = UiNode::new(desktop_components::UiNodeKind::Spacer).with_style(UiStyle {
        background: Some(accent),
        width: UiLength::Percent(percent.max(1)),
        height: UiLength::Px(7),
        min_width: Some(if percent == 0 { 0 } else { 2 }),
        ..UiStyle::default()
    });
    let mut track = UiNode::row(vec![fill]);
    track.style = UiStyle {
        background: Some(ColorToken::PanelControl),
        border: Some(UiBorder {
            width: BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        radius: RadiusToken::Subtle,
        width: UiLength::Fill,
        height: UiLength::Px(9),
        min_width: Some(0),
        ..UiStyle::default()
    };

    UiNode::column(vec![label_row, track]).with_style(UiStyle {
        padding: UiInsets::symmetric(SpaceToken::Xs, SpaceToken::None),
        gap: SpaceToken::Xs,
        width: UiLength::Fill,
        min_width: Some(0),
        text_style: Some(TextStyleToken::Metadata),
        ..UiStyle::default()
    })
}

#[derive(Default)]
struct ActivityIndicator;

impl WidgetBehavior for ActivityIndicator {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        let connection = match &state.connection {
            ConnectionState::Offline => "offline",
            ConnectionState::Connecting => "connecting",
            ConnectionState::Connected { .. } => "connected",
            ConnectionState::Reconnecting { .. } => "reconnecting",
            ConnectionState::Stale { .. } => "stale",
            ConnectionState::Failed { .. } => "failed",
        };
        let activity = if state
            .approvals
            .values()
            .any(|approval| approval.state.as_str() == "pending")
        {
            "waiting for approval"
        } else if state
            .executions
            .values()
            .any(|job| matches!(job.state.as_str(), "queued" | "running"))
        {
            "executing"
        } else {
            state
                .selected_run()
                .map_or("idle", |run| match run.state.as_str() {
                    "created" => "ready",
                    "running" => "thinking / working",
                    "interrupted" => "interrupted",
                    "completed" => "completed",
                    "failed" => "failed",
                    "cancel_requested" => "cancelling",
                    "cancelled" => "cancelled",
                    _ => "unknown",
                })
        };
        UiNode::panel(
            "widget.activity",
            "Activity",
            None,
            vec![UiNode::row(vec![
                UiNode::badge(activity, state_tone(activity)),
                UiNode::badge(connection, state_tone(connection)),
                UiNode::text(format!("revision {}", state.revision)),
            ])],
        )
    }

    fn handle_event(
        &mut self,
        _instance: &WidgetInstanceId,
        _event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        None
    }
}
