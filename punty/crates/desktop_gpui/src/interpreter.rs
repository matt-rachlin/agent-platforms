use std::{collections::HashMap, sync::Arc};

use desktop_components::{
    BadgeTone, ButtonVariant, CrossAxisAlignment, MainAxisAlignment, ScrollAxis, ScrollFollowMode,
    UiActionId, UiEvent, UiEventSink, UiFlexBasis, UiFrameObserver, UiFramePresented, UiId,
    UiInteraction, UiInteractionRequest, UiInteractionResponse, UiLength, UiNode, UiNodeKind,
    UiRole, UiSemantics, UiStyle, UiTargetSnapshot, UiTreeSnapshot, UiTreeSource,
    UiTreeSubscription, UiWindowState,
};
use desktop_theme::{
    ColorToken, FontWeight as ThemeFontWeight, IconPathCommand, IconRegistry, TextStyleToken,
    ThemeTokens,
};
use gpui::{
    AnyElement, App, Bounds, Context, CursorStyle, Div, FocusHandle, FontFallbacks, IntoElement,
    KeyBinding, PathBuilder, Pixels, Role, ScrollHandle, SharedString, Size, Stateful, Window,
    actions, canvas, div, point, prelude::*, px, relative, rgba,
};

use crate::{
    application::{FocusNext, FocusPrevious},
    text_input::{ComposerConfig, ComposerInput},
};

actions!(punty_controls, [Activate, SelectNext, SelectPrevious]);

actions!(
    punty_global_navigation,
    [
        OpenWorkbench,
        OpenRuns,
        OpenTasks,
        OpenAgents,
        OpenFiles,
        OpenContext,
        OpenModels,
        OpenTools,
        OpenArtifacts,
        ToggleDrawer,
    ]
);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum GlobalTarget {
    Workbench,
    Runs,
    Tasks,
    Agents,
    Files,
    Context,
    Models,
    Tools,
    Artifacts,
    Drawer,
}

impl GlobalTarget {
    const fn source_action(self) -> (&'static str, &'static str) {
        match self {
            Self::Workbench => ("shortcut.section.workbench", "shell.section:workbench"),
            Self::Runs => ("shortcut.section.runs", "shell.section:runs"),
            Self::Tasks => ("shortcut.section.tasks", "shell.section:tasks"),
            Self::Agents => ("shortcut.section.agents", "shell.section:agents"),
            Self::Files => ("shortcut.section.files", "shell.section:files"),
            Self::Context => ("shortcut.section.context", "shell.section:context"),
            Self::Models => ("shortcut.section.models", "shell.section:models"),
            Self::Tools => ("shortcut.section.tools", "shell.section:tools"),
            Self::Artifacts => ("shortcut.section.artifacts", "shell.section:artifacts"),
            Self::Drawer => ("shortcut.drawer.toggle", "shell.drawer.toggle"),
        }
    }

    fn event(self) -> UiEvent {
        let (source, action) = self.source_action();
        UiEvent::Activated {
            source: UiId::from(source),
            action: UiActionId::from(action),
        }
    }
}

const SECTION_SHORTCUTS: [(&str, GlobalTarget); 9] = [
    ("alt-1", GlobalTarget::Workbench),
    ("alt-2", GlobalTarget::Runs),
    ("alt-3", GlobalTarget::Tasks),
    ("alt-4", GlobalTarget::Agents),
    ("alt-5", GlobalTarget::Files),
    ("alt-6", GlobalTarget::Context),
    ("alt-7", GlobalTarget::Models),
    ("alt-8", GlobalTarget::Tools),
    ("alt-9", GlobalTarget::Artifacts),
];
const DRAWER_SHORTCUTS: [&str; 2] = ["ctrl-j", "cmd-j"];

pub(crate) fn bind_keys(cx: &mut App) {
    cx.bind_keys([
        KeyBinding::new("enter", Activate, Some("PuntyControl")),
        KeyBinding::new("space", Activate, Some("PuntyControl")),
        KeyBinding::new("enter", Activate, Some("PuntySelect")),
        KeyBinding::new("space", Activate, Some("PuntySelect")),
        KeyBinding::new("down", SelectNext, Some("PuntySelect")),
        KeyBinding::new("right", SelectNext, Some("PuntySelect")),
        KeyBinding::new("up", SelectPrevious, Some("PuntySelect")),
        KeyBinding::new("left", SelectPrevious, Some("PuntySelect")),
        KeyBinding::new("enter", Activate, Some("PuntyScrollJump")),
        KeyBinding::new("space", Activate, Some("PuntyScrollJump")),
        KeyBinding::new(SECTION_SHORTCUTS[0].0, OpenWorkbench, None),
        KeyBinding::new(SECTION_SHORTCUTS[1].0, OpenRuns, None),
        KeyBinding::new(SECTION_SHORTCUTS[2].0, OpenTasks, None),
        KeyBinding::new(SECTION_SHORTCUTS[3].0, OpenAgents, None),
        KeyBinding::new(SECTION_SHORTCUTS[4].0, OpenFiles, None),
        KeyBinding::new(SECTION_SHORTCUTS[5].0, OpenContext, None),
        KeyBinding::new(SECTION_SHORTCUTS[6].0, OpenModels, None),
        KeyBinding::new(SECTION_SHORTCUTS[7].0, OpenTools, None),
        KeyBinding::new(SECTION_SHORTCUTS[8].0, OpenArtifacts, None),
        KeyBinding::new(DRAWER_SHORTCUTS[0], ToggleDrawer, None),
        KeyBinding::new(DRAWER_SHORTCUTS[1], ToggleDrawer, None),
    ]);
}

pub(crate) struct UiTreeView {
    root: UiNode,
    tree_revision: u64,
    source: Option<Arc<dyn UiTreeSource>>,
    _subscription: Option<UiTreeSubscription>,
    observer: Option<Arc<dyn UiFrameObserver>>,
    next_frame_sequence: u64,
    theme: ThemeTokens,
    icons: IconRegistry,
    sink: Arc<dyn UiEventSink>,
    root_focus: FocusHandle,
    control_focus: HashMap<UiId, FocusHandle>,
    inputs: HashMap<UiId, gpui::Entity<ComposerInput>>,
    scrolls: HashMap<String, ScrollViewportState>,
}

#[derive(Clone)]
struct ScrollViewportState {
    handle: ScrollHandle,
    jump_focus: FocusHandle,
    follow: ScrollFollowMode,
    following: bool,
    pending_bottom: bool,
}

pub(crate) struct UiTreeViewConfig {
    pub root: UiNode,
    pub tree_revision: u64,
    pub source: Option<Arc<dyn UiTreeSource>>,
    pub subscription: Option<UiTreeSubscription>,
    pub observer: Option<Arc<dyn UiFrameObserver>>,
    pub theme: ThemeTokens,
    pub icons: IconRegistry,
    pub sink: Arc<dyn UiEventSink>,
}

impl UiTreeView {
    pub(crate) fn new(
        config: UiTreeViewConfig,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        let UiTreeViewConfig {
            root,
            tree_revision,
            source,
            subscription,
            observer,
            theme,
            icons,
            sink,
        } = config;
        let root_focus = cx.focus_handle();
        let mut control_focus = HashMap::new();
        let mut inputs = HashMap::new();
        let mut scrolls = HashMap::new();
        let mut reusable_controls = HashMap::new();
        let mut reusable_inputs = HashMap::new();
        let mut reusable_scrolls = HashMap::new();
        let mut interactive = InteractiveState {
            controls: &mut control_focus,
            inputs: &mut inputs,
            scrolls: &mut scrolls,
            reusable_controls: &mut reusable_controls,
            reusable_inputs: &mut reusable_inputs,
            reusable_scrolls: &mut reusable_scrolls,
        };
        collect_interactive_state(
            &root,
            "root",
            &theme,
            Arc::clone(&sink),
            &mut interactive,
            window,
            cx,
        );
        window.focus(&root_focus, cx);
        Self {
            root,
            tree_revision,
            source,
            _subscription: subscription,
            observer,
            next_frame_sequence: 0,
            theme,
            icons,
            sink,
            root_focus,
            control_focus,
            inputs,
            scrolls,
        }
    }

    /// Pulls exactly one immutable snapshot after a source notification.
    /// Stale, duplicate, and malformed revisions leave the last valid frame in
    /// place. Stable interactive IDs retain their native focus/input entities.
    pub(crate) fn refresh_from_source(&mut self, window: &mut Window, cx: &mut Context<Self>) {
        let Some(source) = self.source.as_ref().map(Arc::clone) else {
            return;
        };
        let snapshot = source.snapshot();
        if !accepts_snapshot(self.tree_revision, &snapshot) {
            return;
        }

        let mut reusable_controls = std::mem::take(&mut self.control_focus);
        let mut reusable_inputs = std::mem::take(&mut self.inputs);
        for state in self.scrolls.values_mut() {
            if state.follow == ScrollFollowMode::End && !state.pending_bottom {
                state.following = is_near_scroll_end(&state.handle);
            }
        }
        let mut reusable_scrolls = std::mem::take(&mut self.scrolls);
        let mut control_focus = HashMap::new();
        let mut inputs = HashMap::new();
        let mut scrolls = HashMap::new();
        let mut interactive = InteractiveState {
            controls: &mut control_focus,
            inputs: &mut inputs,
            scrolls: &mut scrolls,
            reusable_controls: &mut reusable_controls,
            reusable_inputs: &mut reusable_inputs,
            reusable_scrolls: &mut reusable_scrolls,
        };
        collect_interactive_state(
            &snapshot.root,
            "root",
            &self.theme,
            Arc::clone(&self.sink),
            &mut interactive,
            window,
            cx,
        );
        self.root = snapshot.root;
        self.tree_revision = snapshot.revision;
        self.control_focus = control_focus;
        self.inputs = inputs;
        self.scrolls = scrolls;
        cx.notify();
    }

    fn focus_next(&mut self, _: &FocusNext, window: &mut Window, cx: &mut Context<Self>) {
        window.focus_next(cx);
    }

    fn focus_previous(&mut self, _: &FocusPrevious, window: &mut Window, cx: &mut Context<Self>) {
        window.focus_prev(cx);
    }

    fn activate_button(&self, source: UiId, action: UiActionId, disabled: bool) {
        if !disabled {
            self.sink.emit(UiEvent::Activated { source, action });
        }
    }

    fn activate_global(&self, target: GlobalTarget) {
        self.sink.emit(target.event());
    }

    fn open_workbench(&mut self, _: &OpenWorkbench, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Workbench);
    }

    fn open_runs(&mut self, _: &OpenRuns, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Runs);
    }

    fn open_tasks(&mut self, _: &OpenTasks, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Tasks);
    }

    fn open_agents(&mut self, _: &OpenAgents, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Agents);
    }

    fn open_files(&mut self, _: &OpenFiles, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Files);
    }

    fn open_context(&mut self, _: &OpenContext, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Context);
    }

    fn open_models(&mut self, _: &OpenModels, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Models);
    }

    fn open_tools(&mut self, _: &OpenTools, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Tools);
    }

    fn open_artifacts(&mut self, _: &OpenArtifacts, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Artifacts);
    }

    fn toggle_drawer(&mut self, _: &ToggleDrawer, _: &mut Window, _: &mut Context<Self>) {
        self.activate_global(GlobalTarget::Drawer);
    }

    pub(crate) fn drive_interaction(
        &mut self,
        request: UiInteractionRequest,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> UiInteractionResponse {
        let sequence = request.sequence;
        if let Err(error) = request.validate() {
            return UiInteractionResponse::failure(sequence, self.tree_revision, error.to_string());
        }
        let result = match request.interaction {
            UiInteraction::Click { target } => self.drive_click(&target, window, cx),
            UiInteraction::Type {
                target,
                text,
                replace,
            } => self.drive_type(&target, &text, replace, window, cx),
            UiInteraction::Key { .. } => {
                Err("key interactions must be dispatched at the native window boundary".into())
            }
            UiInteraction::Inspect { target } => self
                .target_snapshot(&target, cx)
                .map(Some)
                .ok_or_else(|| format!("stable UI target {} was not found", target.as_str())),
        };
        match result {
            Ok(target) => {
                cx.notify();
                UiInteractionResponse::success(sequence, self.tree_revision, target)
            }
            Err(error) => UiInteractionResponse::failure(sequence, self.tree_revision, error),
        }
    }

    /// Dispatches a key outside any entity update. GPUI actions may synchronously
    /// update the focused entity, so sending a key from inside `drive_interaction`
    /// would create an illegal nested entity update.
    pub(crate) fn drive_key_interaction(
        request: UiInteractionRequest,
        tree_revision: u64,
        window: &mut Window,
        cx: &mut App,
    ) -> UiInteractionResponse {
        let sequence = request.sequence;
        if let Err(error) = request.validate() {
            return UiInteractionResponse::failure(sequence, tree_revision, error.to_string());
        }
        let UiInteraction::Key { keystroke } = request.interaction else {
            return UiInteractionResponse::failure(
                sequence,
                tree_revision,
                "window key dispatcher received a non-key interaction",
            );
        };
        let parsed = match gpui::Keystroke::parse(&keystroke) {
            Ok(parsed) => parsed,
            Err(error) => {
                return UiInteractionResponse::failure(
                    sequence,
                    tree_revision,
                    format!("invalid keystroke {keystroke:?}: {error}"),
                );
            }
        };
        if window.dispatch_keystroke(parsed, cx) {
            UiInteractionResponse::success(sequence, tree_revision, None)
        } else {
            UiInteractionResponse::failure(
                sequence,
                tree_revision,
                format!("keystroke {keystroke:?} was not handled"),
            )
        }
    }

    pub(crate) const fn tree_revision(&self) -> u64 {
        self.tree_revision
    }

    fn drive_click(
        &mut self,
        target: &UiId,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Result<Option<UiTargetSnapshot>, String> {
        enum ClickTarget {
            Button(UiActionId, bool),
            Select(UiActionId, bool),
            TextInput(bool),
        }
        let click_target = match self.root.find_by_id(target).map(|node| &node.kind) {
            Some(UiNodeKind::Button {
                action, disabled, ..
            }) => ClickTarget::Button(action.clone(), *disabled),
            Some(UiNodeKind::Select {
                action, disabled, ..
            }) => ClickTarget::Select(action.clone(), *disabled),
            Some(UiNodeKind::TextInput { disabled, .. }) => ClickTarget::TextInput(*disabled),
            Some(_) => {
                return Err(format!(
                    "stable UI target {} is not interactive",
                    target.as_str()
                ));
            }
            None => {
                return Err(format!(
                    "stable UI target {} was not found",
                    target.as_str()
                ));
            }
        };
        match click_target {
            ClickTarget::Button(_, true)
            | ClickTarget::Select(_, true)
            | ClickTarget::TextInput(true) => {
                return Err(format!("stable UI target {} is disabled", target.as_str()));
            }
            ClickTarget::Button(action, false) => {
                self.activate_button(target.clone(), action, false);
            }
            ClickTarget::Select(action, false) => {
                self.advance_select(target.clone(), action, 1, false, cx);
            }
            ClickTarget::TextInput(false) => {
                let input = self.inputs.get(target).ok_or_else(|| {
                    format!("text input {} has no native entity", target.as_str())
                })?;
                window.focus(&input.read(cx).automation_focus_handle(), cx);
            }
        }
        Ok(self.target_snapshot(target, cx))
    }

    fn drive_type(
        &mut self,
        target: &UiId,
        text: &str,
        replace: bool,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Result<Option<UiTargetSnapshot>, String> {
        let input =
            self.inputs.get(target).cloned().ok_or_else(|| {
                format!("stable UI target {} is not a text input", target.as_str())
            })?;
        input.update(cx, |input, input_cx| {
            input.drive_text(text, replace, window, input_cx)
        })?;
        let mut snapshot = self
            .target_snapshot(target, cx)
            .ok_or_else(|| format!("stable UI target {} was not found", target.as_str()))?;
        snapshot.value = Some(input.read(cx).value());
        Ok(Some(snapshot))
    }

    fn target_snapshot(&self, target: &UiId, cx: &Context<Self>) -> Option<UiTargetSnapshot> {
        let mut snapshot = UiTargetSnapshot::from_node(self.root.find_by_id(target)?)?;
        if let Some(input) = self.inputs.get(target) {
            // The retained native entity can be ahead of the latest controlled
            // snapshot until the application acknowledges a ValueChanged event.
            snapshot.value = Some(input.read(cx).value());
        }
        Some(snapshot)
    }

    fn jump_to_latest(&mut self, key: &str, cx: &mut Context<Self>) {
        let Some(state) = self.scrolls.get_mut(key) else {
            return;
        };
        state.following = true;
        state.pending_bottom = true;
        state.jump_focus = state.jump_focus.clone().tab_stop(false);
        state.handle.scroll_to_bottom();
        cx.notify();
    }

    fn advance_select(
        &mut self,
        source: UiId,
        action: UiActionId,
        direction: isize,
        disabled: bool,
        cx: &mut Context<Self>,
    ) {
        if disabled {
            return;
        }
        let Some(node) = find_node_mut(&mut self.root, &source) else {
            return;
        };
        let UiNodeKind::Select { value, options, .. } = &mut node.kind else {
            return;
        };
        let enabled: Vec<usize> = options
            .iter()
            .enumerate()
            .filter_map(|(index, option)| (!option.disabled).then_some(index))
            .collect();
        if enabled.is_empty() {
            return;
        }
        let current = enabled
            .iter()
            .position(|index| options[*index].value == *value)
            .unwrap_or(0) as isize;
        let next = (current + direction).rem_euclid(enabled.len() as isize) as usize;
        let next_value = options[enabled[next]].value.clone();
        *value = next_value.clone();
        self.sink.emit(UiEvent::SelectionChanged {
            source,
            action,
            value: next_value,
        });
        cx.notify();
    }

    fn render_node(&mut self, node: &UiNode, path: &str, cx: &mut Context<Self>) -> AnyElement {
        self.render_node_with_foreground(node, path, None, cx)
    }

    fn render_node_with_foreground(
        &mut self,
        node: &UiNode,
        path: &str,
        inherited_foreground: Option<ColorToken>,
        cx: &mut Context<Self>,
    ) -> AnyElement {
        let key = node
            .id
            .as_ref()
            .map_or_else(|| path.to_owned(), |id| id.0.clone());
        let effective_foreground = node.style.foreground.or(inherited_foreground);
        match &node.kind {
            UiNodeKind::Text { text } => {
                let token = node.style.text_style.unwrap_or_default();
                let text = display_text(text, &self.theme, token);
                let mut element = apply_text_token(
                    apply_style(
                        div()
                            .min_w(px(0.))
                            .max_w_full()
                            .overflow_hidden()
                            .whitespace_normal()
                            .child(text),
                        &node.style,
                        &self.theme,
                    ),
                    token,
                    &self.theme,
                );
                if let Some(foreground) = effective_foreground {
                    element = element.text_color(color(&self.theme, foreground));
                }
                self.finish_container(element, node, key).into_any_element()
            }
            UiNodeKind::Row { children } => {
                let rendered = children
                    .iter()
                    .enumerate()
                    .map(|(index, child)| {
                        self.render_node_with_foreground(
                            child,
                            &format!("{path}.{index}"),
                            effective_foreground,
                            cx,
                        )
                    })
                    .collect::<Vec<_>>();
                let element = apply_axis_alignment(
                    apply_style(
                        div()
                            .flex()
                            .flex_row()
                            .min_w(px(0.))
                            .min_h(px(0.))
                            .max_w_full()
                            .overflow_hidden(),
                        &node.style,
                        &self.theme,
                    ),
                    &node.style,
                )
                .children(rendered);
                self.finish_container(element, node, key).into_any_element()
            }
            UiNodeKind::Column { children } => {
                let rendered = children
                    .iter()
                    .enumerate()
                    .map(|(index, child)| {
                        self.render_node_with_foreground(
                            child,
                            &format!("{path}.{index}"),
                            effective_foreground,
                            cx,
                        )
                    })
                    .collect::<Vec<_>>();
                let element = apply_axis_alignment(
                    apply_style(
                        div()
                            .flex()
                            .flex_col()
                            .min_w(px(0.))
                            .min_h(px(0.))
                            .max_w_full()
                            .overflow_hidden(),
                        &node.style,
                        &self.theme,
                    ),
                    &node.style,
                )
                .children(rendered);
                self.finish_container(element, node, key).into_any_element()
            }
            UiNodeKind::Panel {
                title,
                subtitle,
                header_actions,
                children,
            } => {
                let action_elements = header_actions
                    .iter()
                    .enumerate()
                    .map(|(index, child)| {
                        self.render_node_with_foreground(
                            child,
                            &format!("{path}.header.{index}"),
                            Some(ColorToken::TextPrimaryLight),
                            cx,
                        )
                    })
                    .collect::<Vec<_>>();
                let child_elements = children
                    .iter()
                    .enumerate()
                    .map(|(index, child)| {
                        self.render_node_with_foreground(
                            child,
                            &format!("{path}.body.{index}"),
                            effective_foreground,
                            cx,
                        )
                    })
                    .collect::<Vec<_>>();
                let title = display_text(title, &self.theme, TextStyleToken::PanelHeading);
                let mut heading = apply_text_token(
                    div()
                        .flex()
                        .flex_col()
                        .flex_grow_1()
                        .min_w(px(0.))
                        .overflow_hidden(),
                    TextStyleToken::PanelHeading,
                    &self.theme,
                )
                .child(div().min_w(px(0.)).max_w_full().truncate().child(title));
                if let Some(subtitle) = subtitle {
                    heading = heading.child(
                        apply_text_token(
                            div().min_w(px(0.)).max_w_full().truncate(),
                            TextStyleToken::Metadata,
                            &self.theme,
                        )
                        .text_color(color(&self.theme, ColorToken::TextMuted))
                        .child(subtitle.clone()),
                    );
                }
                let header = div()
                    .flex()
                    .flex_none()
                    .items_center()
                    .justify_between()
                    .min_w(px(0.))
                    .overflow_hidden()
                    .h(px(f32::from(self.theme.density.panel_header_height)))
                    .px(px(f32::from(self.theme.density.space_md)))
                    .border_b(px(f32::from(self.theme.density.border_panel)))
                    .border_color(color(&self.theme, ColorToken::Border))
                    .bg(color(&self.theme, ColorToken::PanelRaised))
                    .text_color(color(&self.theme, ColorToken::TextPrimaryLight))
                    .child(heading)
                    .child(
                        div()
                            .flex()
                            .flex_none()
                            .items_center()
                            .min_w(px(0.))
                            .overflow_hidden()
                            .gap(px(5.))
                            .children(action_elements),
                    );
                let mut body = panel_body(&key, &self.theme, panel_body_is_bounded(&node.style))
                    .children(child_elements);
                if let Some(background) = node.style.background {
                    body = body.bg(color(&self.theme, background));
                }
                if let Some(foreground) = node.style.foreground {
                    body = body.text_color(color(&self.theme, foreground));
                }
                let element = apply_style(
                    div()
                        .flex()
                        .flex_col()
                        .min_w(px(0.))
                        .min_h(px(0.))
                        .max_w_full()
                        .max_h_full()
                        .overflow_hidden(),
                    &node.style,
                    &self.theme,
                )
                .child(header)
                .child(body);
                self.finish_container(element, node, key).into_any_element()
            }
            UiNodeKind::List { items } => {
                let items = items
                    .iter()
                    .enumerate()
                    .map(|(index, item)| {
                        div().flex_none().min_w(px(0.)).max_w_full().child(
                            self.render_node_with_foreground(
                                item,
                                &format!("{path}.item.{index}"),
                                effective_foreground,
                                cx,
                            ),
                        )
                    })
                    .collect::<Vec<_>>();
                let element = apply_style(
                    div()
                        .flex()
                        .flex_col()
                        .flex_none()
                        .min_w(px(0.))
                        .min_h(px(0.))
                        .max_w_full()
                        .gap(px(f32::from(self.theme.density.space_sm))),
                    &node.style,
                    &self.theme,
                )
                .children(items)
                .id(SharedString::from(key.clone()));
                apply_optional_semantics(element, &node.semantics, &key).into_any_element()
            }
            UiNodeKind::Badge { label, tone } => {
                let (background, foreground) = badge_colors(*tone);
                let element = apply_text_token(
                    apply_control_style(
                        div()
                            .flex()
                            .flex_none()
                            .items_center()
                            .min_w(px(0.))
                            .max_w_full()
                            .overflow_hidden()
                            .whitespace_nowrap()
                            .text_ellipsis()
                            .h(px(f32::from(self.theme.density.control_compact)))
                            .px(px(f32::from(self.theme.density.space_sm)))
                            .rounded(px(f32::from(self.theme.density.radius_subtle)))
                            .bg(color(&self.theme, background))
                            .text_color(color(&self.theme, foreground)),
                        &node.style,
                        &self.theme,
                    ),
                    TextStyleToken::ControlLabel,
                    &self.theme,
                )
                .child(display_text(
                    label,
                    &self.theme,
                    TextStyleToken::ControlLabel,
                ));
                self.finish_container(element, node, key).into_any_element()
            }
            UiNodeKind::Button {
                label,
                icon,
                action,
                variant,
                size,
                disabled,
            } => {
                let is_disabled = *disabled;
                let source = node.id.clone().expect("validated interactive ID");
                let focus = self
                    .control_focus
                    .get(&source)
                    .expect("control focus allocated")
                    .clone();
                let (background, foreground) = button_colors(*variant);
                let mut content = div()
                    .flex()
                    .items_center()
                    .justify_center()
                    .min_w(px(0.))
                    .max_w_full()
                    .overflow_hidden()
                    .gap(px(f32::from(self.theme.density.space_sm)));
                if let Some(icon) = icon {
                    content = content.child(div().flex_none().child(self.render_icon(
                        icon,
                        u16::min(16, self.theme.density.control_height(*size)),
                        foreground,
                    )));
                }
                content = content.child(div().min_w(px(0.)).max_w_full().truncate().child(
                    display_text(label, &self.theme, TextStyleToken::ControlLabel),
                ));
                let source_click = source.clone();
                let action_click = action.clone();
                let source_key = source.clone();
                let action_key = action.clone();
                let focus_ring = color(&self.theme, ColorToken::FocusRing);
                let mut element = apply_text_token(
                    apply_control_style(
                        div()
                            .flex()
                            .flex_shrink_1()
                            .items_center()
                            .justify_center()
                            .min_w(px(0.))
                            .max_w_full()
                            .overflow_hidden()
                            .h(px(f32::from(self.theme.density.control_height(*size))))
                            .px(px(f32::from(self.theme.density.space_md)))
                            .border(px(f32::from(self.theme.density.border_control)))
                            .border_color(color(&self.theme, ColorToken::Border))
                            .rounded(px(f32::from(self.theme.density.radius_control)))
                            .bg(color(&self.theme, background))
                            .text_color(color(&self.theme, foreground)),
                        &node.style,
                        &self.theme,
                    ),
                    TextStyleToken::ControlLabel,
                    &self.theme,
                )
                .id(SharedString::from(key))
                .key_context("PuntyControl")
                .track_focus(&focus)
                .tab_stop(!is_disabled)
                .role(Role::Button)
                .aria_label(label.clone())
                .cursor(if is_disabled {
                    CursorStyle::Arrow
                } else {
                    CursorStyle::PointingHand
                })
                .focus_visible(move |style| style.border_4().border_color(focus_ring))
                .on_click(cx.listener(move |this, _, _, _| {
                    this.activate_button(source_click.clone(), action_click.clone(), is_disabled);
                }))
                .on_action(cx.listener(move |this, _: &Activate, _, _| {
                    this.activate_button(source_key.clone(), action_key.clone(), is_disabled);
                }))
                .child(content);
                if is_disabled {
                    element = element.opacity(0.48);
                }
                apply_optional_semantics(element, &node.semantics, &source.0).into_any_element()
            }
            UiNodeKind::Select {
                value,
                options,
                action,
                disabled,
            } => {
                let is_disabled = *disabled;
                let source = node.id.clone().expect("validated interactive ID");
                let focus = self
                    .control_focus
                    .get(&source)
                    .expect("control focus allocated")
                    .clone();
                let label = options
                    .iter()
                    .find(|option| option.value == *value)
                    .map_or_else(|| value.clone(), |option| option.label.clone());
                let source_click = source.clone();
                let action_click = action.clone();
                let source_activate = source.clone();
                let action_activate = action.clone();
                let source_next = source.clone();
                let action_next = action.clone();
                let source_previous = source.clone();
                let action_previous = action.clone();
                let focus_ring = color(&self.theme, ColorToken::FocusRing);
                let mut element = apply_text_token(
                    apply_control_style(
                        div()
                            .flex()
                            .flex_shrink_1()
                            .items_center()
                            .justify_between()
                            .h(px(f32::from(self.theme.density.control_regular)))
                            .min_w(px(88.))
                            .max_w_full()
                            .overflow_hidden()
                            .px(px(f32::from(self.theme.density.space_md)))
                            .border(px(f32::from(self.theme.density.border_control)))
                            .border_color(color(&self.theme, ColorToken::Border))
                            .rounded(px(f32::from(self.theme.density.radius_control)))
                            .bg(color(&self.theme, ColorToken::PanelControl))
                            .text_color(color(&self.theme, ColorToken::TextPrimaryLight)),
                        &node.style,
                        &self.theme,
                    ),
                    TextStyleToken::ControlLabel,
                    &self.theme,
                )
                .id(SharedString::from(key))
                .key_context("PuntySelect")
                .track_focus(&focus)
                .tab_stop(!is_disabled)
                .role(Role::ComboBox)
                .aria_value(label.clone())
                .cursor(if is_disabled {
                    CursorStyle::Arrow
                } else {
                    CursorStyle::PointingHand
                })
                .focus_visible(move |style| style.border_4().border_color(focus_ring))
                .on_click(cx.listener(move |this, _, _, cx| {
                    this.advance_select(
                        source_click.clone(),
                        action_click.clone(),
                        1,
                        is_disabled,
                        cx,
                    );
                }))
                .on_action(cx.listener(move |this, _: &Activate, _, cx| {
                    this.advance_select(
                        source_activate.clone(),
                        action_activate.clone(),
                        1,
                        is_disabled,
                        cx,
                    );
                }))
                .on_action(cx.listener(move |this, _: &SelectNext, _, cx| {
                    this.advance_select(
                        source_next.clone(),
                        action_next.clone(),
                        1,
                        is_disabled,
                        cx,
                    );
                }))
                .on_action(cx.listener(move |this, _: &SelectPrevious, _, cx| {
                    this.advance_select(
                        source_previous.clone(),
                        action_previous.clone(),
                        -1,
                        is_disabled,
                        cx,
                    );
                }))
                .child(div().flex_grow_1().min_w(px(0.)).truncate().child(label))
                .child(div().flex_none().child(self.render_icon(
                    desktop_theme::icon_ids::CHEVRON_DOWN,
                    14,
                    ColorToken::TextMuted,
                )));
                if is_disabled {
                    element = element.opacity(0.48);
                }
                apply_optional_semantics(element, &node.semantics, &source.0).into_any_element()
            }
            UiNodeKind::TextInput {
                value, multiline, ..
            } => {
                let source = node.id.clone().expect("validated interactive ID");
                let entity = self
                    .inputs
                    .get(&source)
                    .expect("input state allocated")
                    .clone();
                entity.update(cx, |input, cx| {
                    input.sync_external_value(value, cx);
                });
                let input = div()
                    .w_full()
                    .min_w(px(0.))
                    .max_w_full()
                    .overflow_hidden()
                    .child(entity);
                let element = if *multiline {
                    apply_style(input, &node.style, &self.theme).id(SharedString::from(key))
                } else {
                    let label = visible_text_input_label(node).unwrap_or("Text input");
                    let label = display_text(label, &self.theme, TextStyleToken::ControlLabel);
                    let label = apply_text_token(
                        div()
                            .min_w(px(0.))
                            .max_w_full()
                            .overflow_hidden()
                            .whitespace_nowrap()
                            .text_ellipsis()
                            .child(label),
                        TextStyleToken::ControlLabel,
                        &self.theme,
                    )
                    .text_color(color(&self.theme, ColorToken::TextMuted));
                    apply_style(
                        div()
                            .flex()
                            .flex_col()
                            .w_full()
                            .min_w(px(0.))
                            .max_w_full()
                            .overflow_hidden()
                            .gap(px(f32::from(self.theme.density.space_xs))),
                        &node.style,
                        &self.theme,
                    )
                    .id(SharedString::from(key))
                    .child(label)
                    .child(input)
                };
                element.into_any_element()
            }
            UiNodeKind::Scroll {
                axis,
                follow,
                child,
            } => {
                let rendered = self.render_node_with_foreground(
                    child,
                    &format!("{path}.scroll"),
                    effective_foreground,
                    cx,
                );
                let state = self.scrolls.get_mut(&key).expect("scroll state allocated");
                if *follow == ScrollFollowMode::End && !state.pending_bottom {
                    state.following = is_near_scroll_end(&state.handle);
                }
                let show_jump =
                    *follow == ScrollFollowMode::End && !state.following && !state.pending_bottom;
                state.jump_focus = state.jump_focus.clone().tab_stop(show_jump);
                let handle = state.handle.clone();
                let jump_focus = state.jump_focus.clone();
                let scroll_key = key.clone();
                let mut scroller = apply_style(
                    div()
                        .flex()
                        .flex_col()
                        .flex_grow_1()
                        .min_w(px(0.))
                        .min_h(px(0.))
                        .max_w_full()
                        .max_h_full(),
                    &node.style,
                    &self.theme,
                )
                .child(rendered)
                .id(SharedString::from(key.clone()))
                .track_scroll(&handle)
                .on_scroll_wheel(cx.listener(move |this, _, _, cx| {
                    if let Some(state) = this.scrolls.get_mut(&scroll_key) {
                        state.pending_bottom = false;
                    }
                    cx.notify();
                }));
                scroller = match axis {
                    ScrollAxis::Horizontal => scroller.overflow_x_scroll(),
                    ScrollAxis::Vertical => scroller.overflow_y_scroll(),
                    ScrollAxis::Both => scroller.overflow_scroll(),
                };
                let scroller = apply_optional_semantics(scroller, &node.semantics, &key);
                let mut wrapper = div()
                    .relative()
                    .flex()
                    .flex_col()
                    .flex_grow_1()
                    .min_w(px(0.))
                    .min_h(px(0.))
                    .max_w_full()
                    .max_h_full()
                    .overflow_hidden()
                    .child(scroller);
                if show_jump {
                    let click_key = key.clone();
                    let action_key = key.clone();
                    let focus_ring = color(&self.theme, ColorToken::FocusRing);
                    let jump = apply_text_token(
                        div()
                            .flex()
                            .items_center()
                            .justify_center()
                            .h(px(f32::from(self.theme.density.control_compact)))
                            .px(px(f32::from(self.theme.density.space_md)))
                            .border(px(f32::from(self.theme.density.border_control)))
                            .border_color(color(&self.theme, ColorToken::Border))
                            .rounded(px(f32::from(self.theme.density.radius_control)))
                            .bg(color(&self.theme, ColorToken::AccentYellow))
                            .text_color(color(&self.theme, ColorToken::TextPrimaryDark)),
                        TextStyleToken::ControlLabel,
                        &self.theme,
                    )
                    .id(SharedString::from(format!("{key}.jump-latest")))
                    .key_context("PuntyScrollJump")
                    .track_focus(&jump_focus)
                    .tab_stop(true)
                    .role(Role::Button)
                    .aria_label("Jump to latest")
                    .cursor(CursorStyle::PointingHand)
                    .focus_visible(move |style| style.border_4().border_color(focus_ring))
                    .on_click(cx.listener(move |this, _, _, cx| {
                        this.jump_to_latest(&click_key, cx);
                    }))
                    .on_action(cx.listener(move |this, _: &Activate, _, cx| {
                        this.jump_to_latest(&action_key, cx);
                    }))
                    .child("JUMP TO LATEST");
                    wrapper = wrapper.child(
                        div()
                            .absolute()
                            .right(px(f32::from(self.theme.density.space_md)))
                            .bottom(px(f32::from(self.theme.density.space_md)))
                            .child(jump),
                    );
                }
                wrapper.into_any_element()
            }
            UiNodeKind::Icon { icon, size } => {
                let foreground = node
                    .style
                    .foreground
                    .or(inherited_foreground)
                    .unwrap_or(ColorToken::TextPrimaryLight);
                let element = apply_style(
                    div()
                        .w(px(f32::from(*size)))
                        .h(px(f32::from(*size)))
                        .child(self.render_icon(icon, *size, foreground)),
                    &node.style,
                    &self.theme,
                );
                self.finish_container(element, node, key).into_any_element()
            }
            UiNodeKind::Spacer => self
                .finish_container(
                    apply_style(div().flex_grow_1(), &node.style, &self.theme),
                    node,
                    key,
                )
                .into_any_element(),
            UiNodeKind::Divider => self
                .finish_container(
                    apply_style(
                        div()
                            .h(px(f32::from(self.theme.density.border_hairline)))
                            .w_full()
                            .bg(color(&self.theme, ColorToken::BorderSoft)),
                        &node.style,
                        &self.theme,
                    ),
                    node,
                    key,
                )
                .into_any_element(),
        }
    }

    fn finish_container(&self, element: Div, node: &UiNode, key: String) -> Stateful<Div> {
        apply_optional_semantics(
            element.id(SharedString::from(key.clone())),
            &node.semantics,
            &key,
        )
    }

    fn render_icon(&self, icon: &str, size: u16, token: ColorToken) -> AnyElement {
        let Some(descriptor) = self.icons.get(icon).cloned() else {
            return div()
                .w(px(f32::from(size)))
                .h(px(f32::from(size)))
                .child("?")
                .into_any_element();
        };
        let icon_color = color(&self.theme, token);
        canvas(
            |_, _, _| (),
            move |bounds, _, window, _| {
                let [origin_x, origin_y, view_width, view_height] = descriptor.view_box;
                let scale_x = f32::from(bounds.size.width) / view_width;
                let scale_y = f32::from(bounds.size.height) / view_height;
                let convert = |x: f32, y: f32| {
                    point(
                        bounds.left() + px((x - origin_x) * scale_x),
                        bounds.top() + px((y - origin_y) * scale_y),
                    )
                };
                let mut builder =
                    PathBuilder::stroke(px(descriptor.stroke_width * scale_x.min(scale_y)));
                for command in &descriptor.commands {
                    match *command {
                        IconPathCommand::MoveTo { x, y } => builder.move_to(convert(x, y)),
                        IconPathCommand::LineTo { x, y } => builder.line_to(convert(x, y)),
                        IconPathCommand::CubicTo {
                            control_a_x,
                            control_a_y,
                            control_b_x,
                            control_b_y,
                            x,
                            y,
                        } => builder.cubic_bezier_to(
                            convert(x, y),
                            convert(control_a_x, control_a_y),
                            convert(control_b_x, control_b_y),
                        ),
                        IconPathCommand::Close => builder.close(),
                    }
                }
                if let Ok(path) = builder.build() {
                    window.paint_path(path, icon_color);
                }
            },
        )
        .w(px(f32::from(size)))
        .h(px(f32::from(size)))
        .into_any_element()
    }
}

impl gpui::Render for UiTreeView {
    fn render(&mut self, window: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        if let Some(observer) = self.observer.as_ref().map(Arc::clone) {
            self.next_frame_sequence = self.next_frame_sequence.saturating_add(1);
            let frame_sequence = self.next_frame_sequence;
            let tree_revision = self.tree_revision;
            // GPUI drains the first callback after this frame's draw/present.
            // A second bounded platform-frame barrier gives a Wayland
            // compositor one full cycle to expose the committed surface before
            // screenshot readiness is signaled. Neither callback dirties the
            // view, so this is not an animation or polling loop.
            window.on_next_frame(move |window, _| {
                window.on_next_frame(move |window, _| {
                    observer.frame_presented(frame_evidence(window, frame_sequence, tree_revision));
                });
            });
        }
        let root = self.root.clone();
        let rendered = self.render_node(&root, "root", cx);
        div()
            .id("punty-root")
            .role(Role::Application)
            .aria_label("Punty")
            .track_focus(&self.root_focus)
            .on_action(cx.listener(Self::focus_next))
            .on_action(cx.listener(Self::focus_previous))
            .on_action(cx.listener(Self::open_workbench))
            .on_action(cx.listener(Self::open_runs))
            .on_action(cx.listener(Self::open_tasks))
            .on_action(cx.listener(Self::open_agents))
            .on_action(cx.listener(Self::open_files))
            .on_action(cx.listener(Self::open_context))
            .on_action(cx.listener(Self::open_models))
            .on_action(cx.listener(Self::open_tools))
            .on_action(cx.listener(Self::open_artifacts))
            .on_action(cx.listener(Self::toggle_drawer))
            .size_full()
            .min_w(px(0.))
            .min_h(px(0.))
            .overflow_hidden()
            .p(px(f32::from(self.theme.density.space_xs)))
            .bg(color(&self.theme, ColorToken::AppBackground))
            .text_color(color(&self.theme, ColorToken::TextPrimaryLight))
            .child(rendered)
    }
}

struct InteractiveState<'a> {
    controls: &'a mut HashMap<UiId, FocusHandle>,
    inputs: &'a mut HashMap<UiId, gpui::Entity<ComposerInput>>,
    scrolls: &'a mut HashMap<String, ScrollViewportState>,
    reusable_controls: &'a mut HashMap<UiId, FocusHandle>,
    reusable_inputs: &'a mut HashMap<UiId, gpui::Entity<ComposerInput>>,
    reusable_scrolls: &'a mut HashMap<String, ScrollViewportState>,
}

fn collect_interactive_state(
    node: &UiNode,
    path: &str,
    theme: &ThemeTokens,
    sink: Arc<dyn UiEventSink>,
    interactive: &mut InteractiveState<'_>,
    window: &mut Window,
    cx: &mut Context<UiTreeView>,
) {
    let key = node_key(node, path);
    match &node.kind {
        UiNodeKind::Button { disabled, .. } | UiNodeKind::Select { disabled, .. } => {
            if let Some(id) = node.id.clone() {
                let focus = interactive
                    .reusable_controls
                    .remove(&id)
                    .unwrap_or_else(|| cx.focus_handle())
                    .tab_stop(!*disabled);
                interactive.controls.insert(id, focus);
            }
        }
        UiNodeKind::TextInput {
            value,
            placeholder,
            action,
            submit_action,
            multiline,
            rows,
            disabled,
        } => {
            if let Some(id) = node.id.clone() {
                let config = ComposerConfig {
                    source: id.clone(),
                    changed_action: action.clone(),
                    submit_action: submit_action.clone(),
                    value: value.clone(),
                    placeholder: placeholder.clone(),
                    multiline: *multiline,
                    rows: *rows,
                    disabled: *disabled,
                    accessible_label: node
                        .semantics
                        .label
                        .clone()
                        .unwrap_or_else(|| "Text input".into()),
                };
                let theme = theme.clone();
                let sink = Arc::clone(&sink);
                let entity = if let Some(entity) = interactive.reusable_inputs.remove(&id) {
                    entity.update(cx, |input, input_cx| {
                        input.reconfigure(config, theme, sink, input_cx);
                    });
                    entity
                } else {
                    cx.new(move |input_cx| {
                        ComposerInput::new(config, theme, sink, window, input_cx)
                    })
                };
                interactive.inputs.insert(id, entity);
            }
        }
        UiNodeKind::Row { children } | UiNodeKind::Column { children } => {
            for (index, child) in children.iter().enumerate() {
                collect_interactive_state(
                    child,
                    &format!("{path}.{index}"),
                    theme,
                    Arc::clone(&sink),
                    interactive,
                    window,
                    cx,
                );
            }
        }
        UiNodeKind::Panel {
            header_actions,
            children,
            ..
        } => {
            for (index, child) in header_actions.iter().enumerate() {
                collect_interactive_state(
                    child,
                    &format!("{path}.header.{index}"),
                    theme,
                    Arc::clone(&sink),
                    interactive,
                    window,
                    cx,
                );
            }
            for (index, child) in children.iter().enumerate() {
                collect_interactive_state(
                    child,
                    &format!("{path}.body.{index}"),
                    theme,
                    Arc::clone(&sink),
                    interactive,
                    window,
                    cx,
                );
            }
        }
        UiNodeKind::List { items } => {
            for (index, child) in items.iter().enumerate() {
                collect_interactive_state(
                    child,
                    &format!("{path}.item.{index}"),
                    theme,
                    Arc::clone(&sink),
                    interactive,
                    window,
                    cx,
                );
            }
        }
        UiNodeKind::Scroll { follow, child, .. } => {
            let mut state = interactive
                .reusable_scrolls
                .remove(&key)
                .unwrap_or_else(|| ScrollViewportState {
                    handle: ScrollHandle::new(),
                    jump_focus: cx.focus_handle(),
                    follow: *follow,
                    following: *follow == ScrollFollowMode::End,
                    pending_bottom: false,
                });
            if state.follow != *follow {
                state.follow = *follow;
                state.following = *follow == ScrollFollowMode::End;
                state.pending_bottom = false;
            }
            if *follow == ScrollFollowMode::End && (state.following || state.pending_bottom) {
                state.handle.scroll_to_bottom();
            }
            state.jump_focus = state
                .jump_focus
                .clone()
                .tab_stop(*follow == ScrollFollowMode::End && !state.following);
            interactive.scrolls.insert(key, state);
            collect_interactive_state(
                child,
                &format!("{path}.scroll"),
                theme,
                sink,
                interactive,
                window,
                cx,
            );
        }
        UiNodeKind::Text { .. }
        | UiNodeKind::Badge { .. }
        | UiNodeKind::Icon { .. }
        | UiNodeKind::Spacer
        | UiNodeKind::Divider => {}
    }
}

fn node_key(node: &UiNode, path: &str) -> String {
    node.id
        .as_ref()
        .map_or_else(|| path.to_owned(), |id| id.0.clone())
}

const SCROLL_END_THRESHOLD_PX: f32 = 24.;

fn is_near_scroll_end(handle: &ScrollHandle) -> bool {
    near_scroll_end(
        handle.offset().y.as_f32(),
        handle.max_offset().y.as_f32(),
        SCROLL_END_THRESHOLD_PX,
    )
}

fn near_scroll_end(offset_y: f32, max_offset_y: f32, threshold: f32) -> bool {
    max_offset_y <= 0. || -offset_y >= max_offset_y - threshold.max(0.)
}

fn accepts_snapshot(current_revision: u64, snapshot: &UiTreeSnapshot) -> bool {
    snapshot.revision > current_revision && snapshot.root.validate().is_ok()
}

fn frame_evidence(window: &Window, frame_sequence: u64, tree_revision: u64) -> UiFramePresented {
    let viewport = window.viewport_size();
    let placement = window.window_bounds().get_bounds();
    frame_evidence_from_bounds(
        frame_sequence,
        tree_revision,
        viewport,
        placement,
        window.is_maximized(),
        window.is_fullscreen(),
    )
}

fn frame_evidence_from_bounds(
    frame_sequence: u64,
    tree_revision: u64,
    viewport: Size<Pixels>,
    placement: Bounds<Pixels>,
    maximized: bool,
    fullscreen: bool,
) -> UiFramePresented {
    UiFramePresented {
        frame_sequence,
        tree_revision,
        first_presented: frame_sequence == 1,
        viewport_width_px: pixels_to_u32(viewport.width),
        viewport_height_px: pixels_to_u32(viewport.height),
        window: UiWindowState {
            x_px: pixels_to_i32(placement.origin.x),
            y_px: pixels_to_i32(placement.origin.y),
            width_px: pixels_to_u32(placement.size.width),
            height_px: pixels_to_u32(placement.size.height),
            maximized,
            fullscreen,
        },
    }
}

fn pixels_to_i32(value: Pixels) -> i32 {
    value
        .as_f32()
        .round()
        .clamp(i32::MIN as f32, i32::MAX as f32) as i32
}

fn pixels_to_u32(value: Pixels) -> u32 {
    value.as_f32().round().clamp(0., u32::MAX as f32) as u32
}

fn find_node_mut<'a>(node: &'a mut UiNode, id: &UiId) -> Option<&'a mut UiNode> {
    if node.id.as_ref() == Some(id) {
        return Some(node);
    }
    match &mut node.kind {
        UiNodeKind::Row { children } | UiNodeKind::Column { children } => children
            .iter_mut()
            .find_map(|child| find_node_mut(child, id)),
        UiNodeKind::Panel {
            header_actions,
            children,
            ..
        } => header_actions
            .iter_mut()
            .chain(children.iter_mut())
            .find_map(|child| find_node_mut(child, id)),
        UiNodeKind::List { items } => items.iter_mut().find_map(|child| find_node_mut(child, id)),
        UiNodeKind::Scroll { child, .. } => find_node_mut(child, id),
        _ => None,
    }
}

/// Controls remain content-sized in stretching columns unless their neutral
/// style explicitly requests a width. This keeps compact actions from turning
/// into full-pane bars while preserving intentional `Fill` controls.
fn apply_control_style(mut element: Div, style: &UiStyle, theme: &ThemeTokens) -> Div {
    if style.width == UiLength::Auto {
        element = element.self_start();
    }
    apply_style(element, style, theme)
}

fn visible_text_input_label(node: &UiNode) -> Option<&str> {
    if matches!(
        &node.kind,
        UiNodeKind::TextInput {
            multiline: false,
            ..
        }
    ) {
        node.semantics.label.as_deref()
    } else {
        None
    }
}

fn panel_body_is_bounded(style: &UiStyle) -> bool {
    style.height != UiLength::Auto || style.grow > 0 || style.flex_basis != UiFlexBasis::Auto
}

fn panel_body(key: &str, theme: &ThemeTokens, bounded_main_axis: bool) -> Stateful<Div> {
    let mut body = div()
        .flex()
        .flex_col()
        .flex_grow_1()
        .flex_shrink_1()
        .min_w(px(0.))
        .min_h(px(0.))
        .max_w_full()
        .max_h_full()
        .id(SharedString::from(format!("{key}.body")))
        // Panels establish clipping and sizing boundaries. A widget that needs
        // scrolling must opt in with `UiNode::scroll`, avoiding nested,
        // competing scroll regions.
        .overflow_hidden()
        .p(px(f32::from(theme.density.space_md)))
        .gap(px(f32::from(theme.density.space_sm)));
    if bounded_main_axis {
        body = body.flex_basis(relative(0.));
    }
    body
}

fn apply_style(mut element: Div, style: &UiStyle, theme: &ThemeTokens) -> Div {
    if let Some(background) = style.background {
        element = element.bg(color(theme, background));
    }
    if let Some(foreground) = style.foreground {
        element = element.text_color(color(theme, foreground));
    }
    if let Some(border) = style.border {
        element = element
            .border(px(f32::from(theme.density.border(border.width))))
            .border_color(color(theme, border.color));
    }
    element = element
        .rounded(px(f32::from(theme.density.radius(style.radius))))
        .pt(px(f32::from(theme.density.space(style.padding.top))))
        .pr(px(f32::from(theme.density.space(style.padding.right))))
        .pb(px(f32::from(theme.density.space(style.padding.bottom))))
        .pl(px(f32::from(theme.density.space(style.padding.left))))
        .gap(px(f32::from(theme.density.space(style.gap))));
    element = match style.width {
        UiLength::Auto => element,
        UiLength::Fill => element.w_full(),
        UiLength::Px(value) => element.w(px(f32::from(value))),
        UiLength::Percent(value) => element.w(relative(f32::from(value) / 100.)),
    };
    element = match style.height {
        UiLength::Auto => element,
        UiLength::Fill => element.h_full(),
        UiLength::Px(value) => element.h(px(f32::from(value))),
        UiLength::Percent(value) => element.h(relative(f32::from(value) / 100.)),
    };
    if let Some(value) = style.min_width {
        element = element.min_w(px(f32::from(value)));
    }
    if let Some(value) = style.min_height {
        element = element.min_h(px(f32::from(value)));
    }
    element = match style.flex_basis {
        UiFlexBasis::Auto if style.grow > 0 => element.flex_basis(relative(0.)),
        UiFlexBasis::Auto => element,
        UiFlexBasis::Zero => element.flex_basis(relative(0.)),
        UiFlexBasis::Px(value) => element.flex_basis(px(f32::from(value))),
        UiFlexBasis::Percent(value) => element.flex_basis(relative(f32::from(value) / 100.)),
    };
    if style.grow > 0 {
        element = element.flex_grow(f32::from(style.grow));
        if style.shrink.is_none() {
            element = element.flex_shrink_1();
        }
    }
    if let Some(shrink) = style.shrink {
        element = element.flex_shrink(f32::from(shrink));
    }
    if let Some(token) = style.text_style {
        element = apply_text_token(element, token, theme);
    }
    element
}

fn apply_axis_alignment(mut element: Div, style: &UiStyle) -> Div {
    element = match style.main_axis_alignment {
        MainAxisAlignment::Start => element.justify_start(),
        MainAxisAlignment::Center => element.justify_center(),
        MainAxisAlignment::End => element.justify_end(),
        MainAxisAlignment::SpaceBetween => element.justify_between(),
    };
    match style.cross_axis_alignment {
        CrossAxisAlignment::Stretch => element.items_stretch(),
        CrossAxisAlignment::Start => element.items_start(),
        CrossAxisAlignment::Center => element.items_center(),
        CrossAxisAlignment::End => element.items_end(),
    }
}

pub(crate) fn apply_text_token(
    mut element: Div,
    token: TextStyleToken,
    theme: &ThemeTokens,
) -> Div {
    let style = theme.typography.resolve(token);
    let stack = theme.typography.stack(style.face);
    let family = stack
        .families
        .first()
        .cloned()
        .unwrap_or_else(|| "sans-serif".into());
    let mut font = gpui::font(family);
    if stack.families.len() > 1 {
        font.fallbacks = Some(FontFallbacks::from_fonts(stack.families[1..].to_vec()));
    }
    font.weight = match style.weight {
        ThemeFontWeight::Regular => gpui::FontWeight::NORMAL,
        ThemeFontWeight::Medium => gpui::FontWeight::MEDIUM,
        ThemeFontWeight::Semibold => gpui::FontWeight::SEMIBOLD,
        ThemeFontWeight::Bold => gpui::FontWeight::BOLD,
    };
    element = element
        .font(font)
        .text_size(px(style.size_px))
        .line_height(px(style.line_height_px));
    element
}

fn display_text(text: &str, theme: &ThemeTokens, token: TextStyleToken) -> String {
    if theme.typography.resolve(token).uppercase {
        text.to_uppercase()
    } else {
        text.to_owned()
    }
}

fn apply_optional_semantics(
    mut element: Stateful<Div>,
    semantics: &UiSemantics,
    key: &str,
) -> Stateful<Div> {
    if semantics.decorative {
        return element;
    }
    if let Some(role) = role(semantics.role) {
        element = element
            .role(role)
            .accessibility_id(SharedString::from(key.to_owned()));
    }
    if let Some(label) = &semantics.label {
        element = element.aria_label(label.clone());
    }
    if let Some(description) = &semantics.description {
        element = element.aria_description(description.clone());
    }
    if let Some(selected) = semantics.selected {
        element = element.aria_selected(selected);
    }
    if let Some(expanded) = semantics.expanded {
        element = element.aria_expanded(expanded);
    }
    element
}

fn role(role: UiRole) -> Option<Role> {
    match role {
        UiRole::Generic => None,
        UiRole::Application => Some(Role::Application),
        UiRole::Region => Some(Role::Region),
        UiRole::Heading => Some(Role::Heading),
        UiRole::Label => Some(Role::Label),
        UiRole::Button => Some(Role::Button),
        UiRole::ComboBox => Some(Role::ComboBox),
        UiRole::TextInput => Some(Role::TextInput),
        UiRole::List => Some(Role::List),
        UiRole::ListItem => Some(Role::ListItem),
        UiRole::Status => Some(Role::Status),
        UiRole::Alert => Some(Role::Alert),
        // AccessKit 0.24 at this GPUI pin has no passive separator role.
        // `Splitter` would incorrectly advertise an adjustable control.
        UiRole::Separator => None,
        UiRole::Image => Some(Role::Image),
    }
}

fn button_colors(variant: ButtonVariant) -> (ColorToken, ColorToken) {
    match variant {
        ButtonVariant::Primary => (ColorToken::AccentYellow, ColorToken::TextPrimaryDark),
        ButtonVariant::Secondary => (ColorToken::SurfaceRaised, ColorToken::TextPrimaryDark),
        ButtonVariant::Danger => (ColorToken::AccentRed, ColorToken::TextPrimaryLight),
        ButtonVariant::Ghost => (ColorToken::PanelControl, ColorToken::TextPrimaryLight),
    }
}

fn badge_colors(tone: BadgeTone) -> (ColorToken, ColorToken) {
    match tone {
        BadgeTone::Neutral => (ColorToken::Surface, ColorToken::TextPrimaryDark),
        BadgeTone::Info => (ColorToken::AccentBlue, ColorToken::TextPrimaryDark),
        BadgeTone::Success => (ColorToken::AccentGreen, ColorToken::TextPrimaryDark),
        BadgeTone::Warning => (ColorToken::AccentOrange, ColorToken::TextPrimaryDark),
        BadgeTone::Danger => (ColorToken::AccentRed, ColorToken::TextPrimaryLight),
        BadgeTone::Root => (ColorToken::AccentYellow, ColorToken::TextPrimaryDark),
        BadgeTone::Auxiliary => (ColorToken::AccentViolet, ColorToken::TextPrimaryLight),
    }
}

pub(crate) fn color(theme: &ThemeTokens, token: ColorToken) -> gpui::Hsla {
    rgba(theme.palette.resolve(token).as_rgba_hex()).into()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn role_mapping_is_semantic_and_generic_is_filtered() {
        assert_eq!(role(UiRole::Generic), None);
        assert_eq!(role(UiRole::Button), Some(Role::Button));
    }

    #[test]
    fn product_color_mapping_stays_token_based() {
        let theme = ThemeTokens::default();
        let actual = color(&theme, ColorToken::AccentYellow);
        let expected: gpui::Hsla = rgba(0x9b6e2bff).into();
        assert_eq!(actual, expected);
    }

    #[test]
    fn weighted_fill_style_uses_zero_basis_and_explicit_shrink() {
        let theme = ThemeTokens::default();
        let style = UiStyle {
            width: UiLength::Fill,
            height: UiLength::Fill,
            grow: 66,
            ..UiStyle::default()
        };
        let mut element = apply_style(div(), &style, &theme);
        let applied = element.style();

        assert_eq!(applied.size.width, Some(relative(1.).into()));
        assert_eq!(applied.size.height, Some(relative(1.).into()));
        assert_eq!(applied.flex_basis, Some(relative(0.).into()));
        assert_eq!(applied.flex_grow, Some(66.));
        assert_eq!(applied.flex_shrink, Some(1.));
    }

    #[test]
    fn explicit_flex_basis_and_shrink_override_weighted_defaults() {
        let theme = ThemeTokens::default();
        let style = UiStyle {
            flex_basis: UiFlexBasis::Percent(24),
            grow: 2,
            shrink: Some(0),
            ..UiStyle::default()
        };
        let mut element = apply_style(div(), &style, &theme);
        let applied = element.style();

        assert_eq!(applied.flex_basis, Some(relative(0.24).into()));
        assert_eq!(applied.flex_grow, Some(2.));
        assert_eq!(applied.flex_shrink, Some(0.));
    }

    #[test]
    fn compact_controls_do_not_inherit_column_stretch() {
        let theme = ThemeTokens::default();
        let mut compact = apply_control_style(div(), &UiStyle::default(), &theme);
        assert_eq!(compact.style().align_self, Some(gpui::AlignSelf::Start));

        let fill_style = UiStyle {
            width: UiLength::Fill,
            ..UiStyle::default()
        };
        let mut fill = apply_control_style(div(), &fill_style, &theme);
        assert_eq!(fill.style().align_self, None);
        assert_eq!(fill.style().size.width, Some(relative(1.).into()));
    }

    #[test]
    fn panel_body_clips_and_requires_one_explicit_scroll_region() {
        let theme = ThemeTokens::default();
        let mut body = panel_body("test.panel", &theme, true);
        assert_eq!(body.style().flex_basis, Some(relative(0.).into()));
        assert_eq!(body.style().flex_grow, Some(1.));
        assert_eq!(body.style().flex_shrink, Some(1.));
        let overflow = body.style().overflow.clone();
        assert_eq!(overflow.x, Some(gpui::Overflow::Hidden));
        assert_eq!(overflow.y, Some(gpui::Overflow::Hidden));
    }

    #[test]
    fn auto_height_panel_body_keeps_intrinsic_basis_but_bounded_panels_use_zero() {
        let theme = ThemeTokens::default();
        let auto_style = UiStyle::default();
        assert!(!panel_body_is_bounded(&auto_style));
        let mut auto = panel_body("auto", &theme, panel_body_is_bounded(&auto_style));
        assert_eq!(auto.style().flex_basis, None);
        assert_eq!(auto.style().flex_grow, Some(1.));
        assert_eq!(auto.style().flex_shrink, Some(1.));

        let bounded_style = UiStyle {
            height: UiLength::Fill,
            grow: 1,
            ..UiStyle::default()
        };
        assert!(panel_body_is_bounded(&bounded_style));
        let mut bounded = panel_body("bounded", &theme, panel_body_is_bounded(&bounded_style));
        assert_eq!(bounded.style().flex_basis, Some(relative(0.).into()));
    }

    #[test]
    fn single_line_inputs_render_a_persistent_visible_label() {
        let field = UiNode::text_input(
            "workspace.name",
            "Workspace name",
            "",
            "My workspace",
            "workspace.name.changed",
        );
        let composer = UiNode::composer(
            "composer",
            "Message active agent",
            "",
            "Ask the active agent",
            "composer.changed",
            "composer.send",
        );

        assert_eq!(visible_text_input_label(&field), Some("Workspace name"));
        assert_eq!(visible_text_input_label(&composer), None);
    }

    #[test]
    fn live_snapshots_must_advance_and_remain_valid() {
        let valid = UiTreeSnapshot::new(8, UiNode::text("new revision"));
        assert!(accepts_snapshot(7, &valid));
        assert!(!accepts_snapshot(8, &valid));
        assert!(!accepts_snapshot(9, &valid));

        let invalid = UiTreeSnapshot::new(
            9,
            UiNode::column(vec![
                UiNode::text("one").with_id("duplicate"),
                UiNode::text("two").with_id("duplicate"),
            ]),
        );
        assert!(!accepts_snapshot(8, &invalid));
    }

    #[test]
    fn follow_latest_threshold_distinguishes_operator_scroll_away() {
        assert!(near_scroll_end(0., 0., 24.));
        assert!(near_scroll_end(-476., 500., 24.));
        assert!(near_scroll_end(-500., 500., 24.));
        assert!(!near_scroll_end(-475., 500., 24.));
        assert!(!near_scroll_end(-100., 500., 24.));
        assert!(!near_scroll_end(-100., 500., -1.));
    }

    #[test]
    fn frame_evidence_records_revision_viewport_and_restore_placement() {
        let evidence = frame_evidence_from_bounds(
            1,
            42,
            gpui::size(px(1_440.), px(960.)),
            Bounds::new(
                point(px(-24.4), px(18.6)),
                gpui::size(px(1_200.2), px(800.8)),
            ),
            true,
            false,
        );

        assert_eq!(evidence.frame_sequence, 1);
        assert_eq!(evidence.tree_revision, 42);
        assert!(evidence.first_presented);
        assert_eq!(
            (evidence.viewport_width_px, evidence.viewport_height_px),
            (1_440, 960)
        );
        assert_eq!(evidence.window.x_px, -24);
        assert_eq!(evidence.window.y_px, 19);
        assert_eq!(evidence.window.width_px, 1_200);
        assert_eq!(evidence.window.height_px, 801);
        assert!(evidence.window.maximized);
        assert!(!evidence.window.fullscreen);
    }

    #[test]
    fn global_shortcut_contract_is_complete_and_uses_shell_action_ids() {
        assert_eq!(SECTION_SHORTCUTS.len(), 9);
        for (index, (keystroke, target)) in SECTION_SHORTCUTS.iter().enumerate() {
            assert_eq!(*keystroke, format!("alt-{}", index + 1));
            let UiEvent::Activated { source, action } = target.event() else {
                unreachable!();
            };
            assert!(source.as_str().starts_with("shortcut.section."));
            assert!(action.as_str().starts_with("shell.section:"));
        }
        assert_eq!(DRAWER_SHORTCUTS, ["ctrl-j", "cmd-j"]);
        assert_eq!(
            GlobalTarget::Drawer.source_action(),
            ("shortcut.drawer.toggle", "shell.drawer.toggle")
        );
        assert_eq!(
            SECTION_SHORTCUTS.map(|(_, target)| target.source_action().1),
            [
                "shell.section:workbench",
                "shell.section:runs",
                "shell.section:tasks",
                "shell.section:agents",
                "shell.section:files",
                "shell.section:context",
                "shell.section:models",
                "shell.section:tools",
                "shell.section:artifacts",
            ]
        );
    }
}
