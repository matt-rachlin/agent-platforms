use std::collections::BTreeSet;
use std::sync::Arc;

use desktop_api::{InteractionMode, ReasoningEffort, RunId};
use desktop_components::{
    BadgeTone, SelectOption, UiBorder, UiInsets, UiLength, UiNode, UiNodeKind, UiStyle,
};
use desktop_shell::{
    DockRegion, LogicalSize, WidgetCapability, WidgetDescriptor, WidgetFactory, WidgetId,
    WidgetInstanceId,
};
use desktop_state::{DesktopAction, DesktopReadModel, PendingState, ResourceClass, ResourceState};
use desktop_theme::{BorderToken, ColorToken, RadiusToken, SpaceToken};

use crate::common::{TypedWidgetFactory, WidgetBehavior, event_parts};

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(TypedWidgetFactory::<InferenceControls>::new(
        WidgetDescriptor {
            id: WidgetId::from("inference-controls"),
            title: "Inference controls",
            icon: desktop_theme::icon_ids::SETTINGS,
            default_region: DockRegion::Center,
            min_size: LogicalSize {
                width: 430.0,
                height: 100.0,
            },
            preferred_size: LogicalSize {
                width: 980.0,
                height: 132.0,
            },
            singleton: false,
            capabilities: &[WidgetCapability::Commands, WidgetCapability::Resize],
        },
    ))
}

#[derive(Default)]
struct InferenceControls {
    run_id: Option<RunId>,
    model_profile: String,
}

impl WidgetBehavior for InferenceControls {
    fn render(&mut self, _instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode {
        self.run_id = state.selected_run_id.clone();
        let run = state.selected_run();
        let pending_route = state.pending_actions.values().find(|pending| {
            matches!(
                &pending.action,
                DesktopAction::UpdateInference { run_id, .. }
                    if Some(run_id) == state.selected_run_id.as_ref()
            ) && !matches!(pending.state, PendingState::Failed { .. })
        });
        self.model_profile = pending_route
            .and_then(|pending| match &pending.action {
                DesktopAction::UpdateInference { model_profile, .. } => Some(model_profile.clone()),
                _ => None,
            })
            .or_else(|| run.map(|run| run.model_profile.clone()))
            .unwrap_or_else(|| "logical/general".to_owned());
        let preferences = state.inference_preferences_for_selected_run();
        let disabled = run.is_none();

        let mut profiles = BTreeSet::new();
        profiles.insert(self.model_profile.clone());
        for model in &state.models {
            profiles.extend(model.profiles.iter().cloned());
        }
        let profile = disabled_select(
            UiNode::select(
                "inference.profile",
                "Routing profile",
                self.model_profile.clone(),
                profiles
                    .into_iter()
                    .map(|value| SelectOption::new(value.clone(), value))
                    .collect(),
                "inference.profile",
            ),
            disabled || pending_route.is_some(),
        );

        let model_value = pending_route
            .and_then(|pending| match &pending.action {
                DesktopAction::UpdateInference {
                    model_selection, ..
                } => Some(model_selection.clone()),
                _ => None,
            })
            .flatten()
            .or_else(|| run.and_then(|run| run.model_selection.clone()))
            .unwrap_or_else(|| "__auto__".to_owned());
        let mut model_options = vec![SelectOption::new("__auto__", "Automatic route")];
        model_options.extend(state.models.iter().map(|model| {
            let mut option = SelectOption::new(model.selection(), model.selection());
            option.disabled = !model.enabled || !model.healthy;
            option
        }));
        if model_value != "__auto__"
            && !model_options
                .iter()
                .any(|option| option.value == model_value)
        {
            let mut unavailable =
                SelectOption::new(model_value.clone(), format!("Unavailable · {model_value}"));
            unavailable.disabled = true;
            model_options.push(unavailable);
        }
        let model = disabled_select(
            UiNode::select(
                "inference.model",
                "Exact model",
                model_value.clone(),
                model_options,
                "inference.model",
            ),
            disabled || pending_route.is_some(),
        );
        let mode = disabled_select(
            UiNode::select(
                "inference.mode",
                "Turn mode",
                mode_value(&preferences.mode),
                vec![
                    SelectOption::new("discuss", "Discuss"),
                    SelectOption::new("plan", "Plan"),
                    SelectOption::new("execute", "Execute"),
                    SelectOption::new("review", "Review"),
                ],
                "inference.mode",
            ),
            disabled,
        );
        let reasoning_values = supported_reasoning(state, &model_value);
        let mut reasoning_options = vec![SelectOption::new("__auto__", "Automatic")];
        reasoning_options.extend(
            reasoning_values
                .iter()
                .map(|value| SelectOption::new(value, reasoning_label(value))),
        );
        let reasoning_value = preferences
            .reasoning_effort
            .as_ref()
            .map(reasoning_value)
            .unwrap_or_else(|| "__auto__".to_owned());
        if !reasoning_options
            .iter()
            .any(|option| option.value == reasoning_value)
        {
            let mut unavailable = SelectOption::new(
                reasoning_value.clone(),
                format!("Unavailable · {reasoning_value}"),
            );
            unavailable.disabled = true;
            reasoning_options.push(unavailable);
        }
        let thinking = disabled_select(
            UiNode::select(
                "inference.thinking",
                "Native thinking",
                reasoning_value,
                reasoning_options,
                "inference.thinking",
            ),
            disabled || (model_value == "__auto__" && reasoning_values.is_empty()),
        );
        let mut rows = Vec::new();
        if let Some(notice) = inference_notice(state, pending_route.is_some()) {
            rows.push(notice);
        }
        rows.extend([
            UiNode::row(vec![
                inference_control("PROFILE", profile),
                inference_control("MODEL", model),
            ]),
            UiNode::row(vec![
                inference_control("MODE", mode),
                inference_control("THINKING", thinking),
            ]),
        ]);
        let mut controls = UiNode::column(rows);
        controls.id = Some("widget.inference".into());
        controls.style = UiStyle {
            background: Some(ColorToken::Frame),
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
        controls
    }

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &desktop_components::UiEvent,
    ) -> Option<DesktopAction> {
        let (action, value) = event_parts(instance, event)?;
        let run_id = self.run_id.clone()?;
        match action {
            "inference.profile" => {
                self.model_profile = value?.to_owned();
                Some(DesktopAction::UpdateInference {
                    run_id,
                    model_profile: self.model_profile.clone(),
                    model_selection: None,
                })
            }
            "inference.model" => Some(DesktopAction::UpdateInference {
                run_id,
                model_profile: self.model_profile.clone(),
                model_selection: non_auto(value?),
            }),
            "inference.mode" => Some(DesktopAction::UpdateTurnPreferences {
                run_id,
                mode: Some(parse_mode(value?)),
                model_profile_override: None,
                reasoning_effort: None,
            }),
            "inference.thinking" => Some(DesktopAction::UpdateTurnPreferences {
                run_id,
                mode: None,
                model_profile_override: None,
                reasoning_effort: Some(parse_reasoning(value?)),
            }),
            _ => None,
        }
    }
}

fn inference_notice(state: &DesktopReadModel, saving: bool) -> Option<UiNode> {
    if state.selected_run_id.is_none() {
        return Some(inference_status(
            "inference.no-run",
            "NO RUN SELECTED",
            "Select a run to configure routing and turn behavior.",
            BadgeTone::Neutral,
            ColorToken::BorderSoft,
        ));
    }
    if let Some(reason) = state.pending_actions.values().find_map(|pending| {
        let matches_run = matches!(
            &pending.action,
            DesktopAction::UpdateInference { run_id, .. }
                if Some(run_id) == state.selected_run_id.as_ref()
        );
        (matches_run).then(|| pending.failure_reason()).flatten()
    }) {
        return Some(inference_status(
            "inference.failed",
            "ROUTE UPDATE FAILED",
            reason,
            BadgeTone::Danger,
            ColorToken::AccentRed,
        ));
    }
    if saving {
        return Some(inference_status(
            "inference.saving",
            "SAVING ROUTE",
            "Waiting for the updated run projection and canonical evidence.",
            BadgeTone::Info,
            ColorToken::AccentBlue,
        ));
    }
    match state.resource_state(ResourceClass::Models) {
        Some(ResourceState::Loading) => Some(inference_status(
            "inference.loading-models",
            "LOADING MODELS",
            "Automatic routing remains available while model health is fetched.",
            BadgeTone::Info,
            ColorToken::AccentBlue,
        )),
        Some(ResourceState::Unavailable { reason }) => Some(inference_status(
            "inference.models-unavailable",
            "MODEL CATALOG UNAVAILABLE",
            reason,
            BadgeTone::Warning,
            ColorToken::AccentOrange,
        )),
        Some(ResourceState::Failed { reason }) => Some(inference_status(
            "inference.models-failed",
            "MODEL LOAD FAILED",
            reason,
            BadgeTone::Danger,
            ColorToken::AccentRed,
        )),
        Some(ResourceState::Stale { reason }) => Some(inference_status(
            "inference.models-stale",
            "MODEL HEALTH STALE",
            reason,
            BadgeTone::Warning,
            ColorToken::AccentOrange,
        )),
        Some(ResourceState::Ready) | None => None,
    }
}

fn inference_status(
    id: &str,
    label: &str,
    detail: &str,
    tone: BadgeTone,
    accent: ColorToken,
) -> UiNode {
    let mut node = UiNode::row(vec![
        UiNode::badge(label, tone),
        UiNode::text(detail.to_owned()),
    ])
    .with_id(id);
    node.style = UiStyle {
        background: Some(ColorToken::Paper),
        foreground: Some(ColorToken::TextPrimaryDark),
        border: Some(UiBorder {
            width: BorderToken::Hairline,
            color: accent,
        }),
        radius: RadiusToken::Subtle,
        padding: UiInsets::symmetric(SpaceToken::Xs, SpaceToken::Sm),
        gap: SpaceToken::Sm,
        width: UiLength::Fill,
        min_width: Some(0),
        ..UiStyle::default()
    };
    node
}

fn inference_control(label: &str, mut control: UiNode) -> UiNode {
    control.style.background = Some(ColorToken::Paper);
    control.style.foreground = Some(ColorToken::TextPrimaryDark);
    control.style.width = UiLength::Fill;
    control.style.min_width = Some(0);
    control.style.grow = 1;
    let mut group = UiNode::row(vec![UiNode::badge(label, BadgeTone::Neutral), control]);
    group.style.width = UiLength::Fill;
    group.style.min_width = Some(0);
    group.style.grow = 1;
    group.style.gap = SpaceToken::Xs;
    group
}

fn disabled_select(mut node: UiNode, disabled: bool) -> UiNode {
    if let UiNodeKind::Select {
        disabled: current, ..
    } = &mut node.kind
    {
        *current = disabled;
    }
    node.semantics.disabled = disabled;
    node
}

fn supported_reasoning(state: &DesktopReadModel, selection: &str) -> Vec<String> {
    let Some(model) = state
        .models
        .iter()
        .find(|model| model.selection() == selection)
    else {
        return Vec::new();
    };
    if !model.capabilities.iter().any(|value| value == "reasoning") {
        return Vec::new();
    }
    model
        .metadata
        .get("reasoning_efforts")
        .and_then(serde_json::Value::as_array)
        .map(|values| {
            values
                .iter()
                .filter_map(serde_json::Value::as_str)
                .map(str::to_owned)
                .collect()
        })
        .unwrap_or_else(|| vec!["low".into(), "medium".into(), "high".into()])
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

fn reasoning_value(value: &ReasoningEffort) -> String {
    match value {
        ReasoningEffort::None => "none",
        ReasoningEffort::Enabled => "enabled",
        ReasoningEffort::Minimal => "minimal",
        ReasoningEffort::Low => "low",
        ReasoningEffort::Medium => "medium",
        ReasoningEffort::High => "high",
        ReasoningEffort::Xhigh => "xhigh",
        ReasoningEffort::Max => "max",
    }
    .to_owned()
}

fn reasoning_label(value: &str) -> &'static str {
    match value {
        "none" => "Off",
        "enabled" => "Enabled",
        "minimal" => "Minimal",
        "low" => "Low",
        "medium" => "Medium",
        "high" => "High",
        "xhigh" => "Very high",
        "max" => "Max",
        _ => "Provider native",
    }
}

fn parse_reasoning(value: &str) -> Option<ReasoningEffort> {
    Some(match value {
        "" => return None,
        "none" => ReasoningEffort::None,
        "enabled" => ReasoningEffort::Enabled,
        "minimal" => ReasoningEffort::Minimal,
        "low" => ReasoningEffort::Low,
        "medium" => ReasoningEffort::Medium,
        "high" => ReasoningEffort::High,
        "xhigh" => ReasoningEffort::Xhigh,
        "max" => ReasoningEffort::Max,
        _ => return None,
    })
}

fn non_auto(value: &str) -> Option<String> {
    (value != "__auto__" && !value.is_empty()).then(|| value.to_owned())
}

#[cfg(test)]
mod tests {
    use desktop_components::{UiActionId, UiEvent, UiId};

    use super::*;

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

    fn changed(instance: &WidgetInstanceId, action: &str, value: &str) -> UiEvent {
        UiEvent::SelectionChanged {
            source: UiId::from(action),
            action: UiActionId::new(format!("{action}::{}", instance.0)),
            value: value.to_owned(),
        }
    }

    #[test]
    fn controls_render_as_two_compact_rows_with_explicit_no_run_state() {
        let tree = InferenceControls::default().render(
            &WidgetInstanceId::from("inference-test"),
            &DesktopReadModel::default(),
        );
        assert!(has_id(&tree, "inference.no-run"));
        for id in [
            "inference.profile",
            "inference.model",
            "inference.mode",
            "inference.thinking",
        ] {
            assert!(has_id(&tree, id));
        }
        assert_eq!(tree.validate(), Ok(()));
    }

    #[test]
    fn model_selection_emits_an_authoritative_route_update() {
        let instance = WidgetInstanceId::from("inference-test");
        let run_id = RunId::new("run-1");
        let mut controls = InferenceControls {
            run_id: Some(run_id.clone()),
            model_profile: "logical/coding".to_owned(),
        };
        let action = controls
            .handle_event(
                &instance,
                &changed(&instance, "inference.model", "openai/gpt-test"),
            )
            .expect("route action");
        assert_eq!(
            action,
            DesktopAction::UpdateInference {
                run_id,
                model_profile: "logical/coding".to_owned(),
                model_selection: Some("openai/gpt-test".to_owned()),
            }
        );
    }

    #[test]
    fn automatic_thinking_is_an_explicit_nullable_preference() {
        assert_eq!(parse_reasoning("__auto__"), None);
        assert_eq!(parse_reasoning("high"), Some(ReasoningEffort::High));
    }
}
