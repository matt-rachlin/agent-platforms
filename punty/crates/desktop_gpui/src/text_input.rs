use std::{ops::Range, sync::Arc};

use desktop_components::{UiActionId, UiEvent, UiEventSink, UiId};
use desktop_theme::{ColorToken, TextStyleToken, ThemeTokens};
use gpui::{
    App, Bounds, ClipboardItem, Context, CursorStyle, Element, ElementId, ElementInputHandler,
    Entity, EntityInputHandler, FocusHandle, Focusable, GlobalElementId, InspectorElementId,
    IntoElement, KeyBinding, LayoutId, MouseButton, MouseDownEvent, MouseMoveEvent, MouseUpEvent,
    PaintQuad, Pixels, Point, ShapedLine, SharedString, Style, Subscription, TextAlign, TextRun,
    UTF16Selection, Window, actions, div, fill, point, prelude::*, px, relative, size,
};
use unicode_segmentation::UnicodeSegmentation;

use crate::interpreter::{apply_text_token, color};

const MAX_INPUT_BYTES: usize = 2 * 1024 * 1024;
const SELECT_ALL_KEY_EQUIVALENTS: [&str; 2] = ["cmd-a", "ctrl-a"];

actions!(
    punty_text_input,
    [
        Backspace,
        Delete,
        Left,
        Right,
        SelectLeft,
        SelectRight,
        SelectAll,
        Home,
        End,
        Paste,
        Cut,
        Copy,
        Submit,
        Newline,
    ]
);

pub(crate) fn bind_keys(cx: &mut App) {
    let context = Some("PuntyTextInput");
    cx.bind_keys([
        KeyBinding::new("backspace", Backspace, context),
        KeyBinding::new("delete", Delete, context),
        KeyBinding::new("left", Left, context),
        KeyBinding::new("right", Right, context),
        KeyBinding::new("shift-left", SelectLeft, context),
        KeyBinding::new("shift-right", SelectRight, context),
        KeyBinding::new(SELECT_ALL_KEY_EQUIVALENTS[0], SelectAll, context),
        KeyBinding::new(SELECT_ALL_KEY_EQUIVALENTS[1], SelectAll, context),
        KeyBinding::new("cmd-v", Paste, context),
        KeyBinding::new("cmd-c", Copy, context),
        KeyBinding::new("cmd-x", Cut, context),
        KeyBinding::new("home", Home, context),
        KeyBinding::new("end", End, context),
        KeyBinding::new("enter", Submit, context),
        KeyBinding::new("shift-enter", Newline, context),
    ]);
}

#[derive(Clone, Debug)]
pub(crate) struct ComposerConfig {
    pub source: UiId,
    pub changed_action: UiActionId,
    pub submit_action: Option<UiActionId>,
    pub value: String,
    pub placeholder: String,
    pub multiline: bool,
    pub rows: u8,
    pub disabled: bool,
    pub accessible_label: String,
}

pub(crate) struct ComposerInput {
    config: ComposerConfig,
    theme: ThemeTokens,
    sink: Arc<dyn UiEventSink>,
    focus_handle: FocusHandle,
    content: SharedString,
    last_external_value: String,
    selected_range: Range<usize>,
    selection_reversed: bool,
    marked_range: Option<Range<usize>>,
    last_lines: Vec<HitLine>,
    last_bounds: Option<Bounds<Pixels>>,
    is_selecting: bool,
    _subscriptions: Vec<Subscription>,
}

impl ComposerInput {
    pub(crate) fn new(
        mut config: ComposerConfig,
        theme: ThemeTokens,
        sink: Arc<dyn UiEventSink>,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Self {
        config.rows = config.rows.max(1);
        let focus_handle = cx.focus_handle().tab_stop(!config.disabled);
        let focus_subscription = cx.on_focus(&focus_handle, window, |this, _, _| {
            this.sink.emit(UiEvent::FocusChanged {
                source: this.config.source.clone(),
                focused: true,
            });
        });
        let blur_subscription = cx.on_blur(&focus_handle, window, |this, _, _| {
            this.sink.emit(UiEvent::FocusChanged {
                source: this.config.source.clone(),
                focused: false,
            });
        });
        let cursor = config.value.len();
        Self {
            content: config.value.clone().into(),
            last_external_value: config.value.clone(),
            config,
            theme,
            sink,
            focus_handle,
            selected_range: cursor..cursor,
            selection_reversed: false,
            marked_range: None,
            last_lines: Vec::new(),
            last_bounds: None,
            is_selecting: false,
            _subscriptions: vec![focus_subscription, blur_subscription],
        }
    }

    /// Applies a controlled external value without overwriting unacknowledged
    /// local typing on every parent render.
    pub(crate) fn sync_external_value(&mut self, value: &str, cx: &mut Context<Self>) {
        match classify_external_value(&self.last_external_value, &self.content, value) {
            ExternalValueChange::Unchanged => {}
            ExternalValueChange::Acknowledged => {
                // Application state caught up with local typing. Advance the
                // baseline without disturbing caret, selection, or marked text.
                self.last_external_value = value.to_owned();
            }
            ExternalValueChange::Replace => {
                self.last_external_value = value.to_owned();
                self.content = value.to_owned().into();
                let cursor = self.content.len();
                self.selected_range = cursor..cursor;
                self.selection_reversed = false;
                self.marked_range = None;
                cx.notify();
            }
        }
    }

    /// Rebinds a retained input entity to a newer declarative tree node.
    ///
    /// Stable IDs keep focus, selection, marked text, and locally typed content
    /// alive across tree revisions. Controlled values still use the normal
    /// external-value gate so a duplicate parent value cannot erase typing that
    /// has not yet been acknowledged by application state.
    pub(crate) fn reconfigure(
        &mut self,
        mut config: ComposerConfig,
        theme: ThemeTokens,
        sink: Arc<dyn UiEventSink>,
        cx: &mut Context<Self>,
    ) {
        config.rows = config.rows.max(1);
        let external_value = config.value.clone();
        self.focus_handle = self.focus_handle.clone().tab_stop(!config.disabled);
        self.config = config;
        self.theme = theme;
        self.sink = sink;
        self.sync_external_value(&external_value, cx);
        cx.notify();
    }

    pub(crate) fn automation_focus_handle(&self) -> FocusHandle {
        self.focus_handle.clone()
    }

    pub(crate) fn value(&self) -> String {
        self.content.to_string()
    }

    /// Drives the same native mutation path as platform text input so workflow
    /// automation exercises focus, normalization, limits, and ValueChanged
    /// emission instead of mutating the declarative tree out of band.
    pub(crate) fn drive_text(
        &mut self,
        text: &str,
        replace: bool,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) -> Result<(), String> {
        if self.config.disabled {
            return Err(format!(
                "stable UI target {} is disabled",
                self.config.source.as_str()
            ));
        }
        window.focus(&self.focus_handle, cx);
        if replace {
            self.selected_range = 0..self.content.len();
            self.selection_reversed = false;
        }
        self.replace_text_in_range(None, text, window, cx);
        Ok(())
    }

    fn left(&mut self, _: &Left, _: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            self.move_to(self.previous_boundary(self.cursor_offset()), cx);
        } else {
            self.move_to(self.selected_range.start, cx);
        }
    }

    fn right(&mut self, _: &Right, _: &mut Window, cx: &mut Context<Self>) {
        if self.selected_range.is_empty() {
            self.move_to(self.next_boundary(self.cursor_offset()), cx);
        } else {
            self.move_to(self.selected_range.end, cx);
        }
    }

    fn select_left(&mut self, _: &SelectLeft, _: &mut Window, cx: &mut Context<Self>) {
        self.select_to(self.previous_boundary(self.cursor_offset()), cx);
    }

    fn select_right(&mut self, _: &SelectRight, _: &mut Window, cx: &mut Context<Self>) {
        self.select_to(self.next_boundary(self.cursor_offset()), cx);
    }

    fn select_all(&mut self, _: &SelectAll, _: &mut Window, cx: &mut Context<Self>) {
        self.move_to(0, cx);
        self.select_to(self.content.len(), cx);
    }

    fn home(&mut self, _: &Home, _: &mut Window, cx: &mut Context<Self>) {
        let cursor = self.cursor_offset();
        let line_start = self.content[..cursor]
            .rfind('\n')
            .map_or(0, |index| index + 1);
        self.move_to(line_start, cx);
    }

    fn end(&mut self, _: &End, _: &mut Window, cx: &mut Context<Self>) {
        let cursor = self.cursor_offset();
        let line_end = self.content[cursor..]
            .find('\n')
            .map_or(self.content.len(), |index| cursor + index);
        self.move_to(line_end, cx);
    }

    fn backspace(&mut self, _: &Backspace, window: &mut Window, cx: &mut Context<Self>) {
        if self.config.disabled {
            return;
        }
        if self.selected_range.is_empty() {
            let previous = self.previous_boundary(self.cursor_offset());
            if previous == self.cursor_offset() {
                window.play_system_bell();
                return;
            }
            self.select_to(previous, cx);
        }
        self.replace_text_in_range(None, "", window, cx);
    }

    fn delete(&mut self, _: &Delete, window: &mut Window, cx: &mut Context<Self>) {
        if self.config.disabled {
            return;
        }
        if self.selected_range.is_empty() {
            let next = self.next_boundary(self.cursor_offset());
            if next == self.cursor_offset() {
                window.play_system_bell();
                return;
            }
            self.select_to(next, cx);
        }
        self.replace_text_in_range(None, "", window, cx);
    }

    fn paste(&mut self, _: &Paste, window: &mut Window, cx: &mut Context<Self>) {
        if self.config.disabled {
            return;
        }
        if let Some(text) = cx.read_from_clipboard().and_then(|item| item.text()) {
            self.replace_text_in_range(None, &text, window, cx);
        }
    }

    fn copy(&mut self, _: &Copy, _: &mut Window, cx: &mut Context<Self>) {
        if !self.selected_range.is_empty() {
            cx.write_to_clipboard(ClipboardItem::new_string(
                self.content[self.selected_range.clone()].to_owned(),
            ));
        }
    }

    fn cut(&mut self, _: &Cut, window: &mut Window, cx: &mut Context<Self>) {
        if self.config.disabled || self.selected_range.is_empty() {
            return;
        }
        cx.write_to_clipboard(ClipboardItem::new_string(
            self.content[self.selected_range.clone()].to_owned(),
        ));
        self.replace_text_in_range(None, "", window, cx);
    }

    fn submit(&mut self, _: &Submit, window: &mut Window, cx: &mut Context<Self>) {
        if self.config.disabled {
            return;
        }
        if let Some(action) = &self.config.submit_action {
            self.sink.emit(UiEvent::Submitted {
                source: self.config.source.clone(),
                action: action.clone(),
                value: self.content.to_string(),
            });
        } else if self.config.multiline {
            self.replace_text_in_range(None, "\n", window, cx);
        }
    }

    fn newline(&mut self, _: &Newline, window: &mut Window, cx: &mut Context<Self>) {
        if self.config.multiline && !self.config.disabled {
            self.replace_text_in_range(None, "\n", window, cx);
        }
    }

    fn on_mouse_down(
        &mut self,
        event: &MouseDownEvent,
        window: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.config.disabled {
            return;
        }
        window.focus(&self.focus_handle, cx);
        self.is_selecting = true;
        let offset = self.index_for_mouse_position(event.position);
        if event.modifiers.shift {
            self.select_to(offset, cx);
        } else {
            self.move_to(offset, cx);
        }
    }

    fn on_mouse_up(&mut self, _: &MouseUpEvent, _: &mut Window, _: &mut Context<Self>) {
        self.is_selecting = false;
    }

    fn on_mouse_move(&mut self, event: &MouseMoveEvent, _: &mut Window, cx: &mut Context<Self>) {
        if self.is_selecting {
            self.select_to(self.index_for_mouse_position(event.position), cx);
        }
    }

    fn move_to(&mut self, offset: usize, cx: &mut Context<Self>) {
        let offset = clamp_to_boundary(&self.content, offset);
        self.selected_range = offset..offset;
        self.selection_reversed = false;
        cx.notify();
    }

    fn select_to(&mut self, offset: usize, cx: &mut Context<Self>) {
        let offset = clamp_to_boundary(&self.content, offset);
        if self.selection_reversed {
            self.selected_range.start = offset;
        } else {
            self.selected_range.end = offset;
        }
        if self.selected_range.end < self.selected_range.start {
            self.selection_reversed = !self.selection_reversed;
            self.selected_range = self.selected_range.end..self.selected_range.start;
        }
        cx.notify();
    }

    fn cursor_offset(&self) -> usize {
        if self.selection_reversed {
            self.selected_range.start
        } else {
            self.selected_range.end
        }
    }

    fn previous_boundary(&self, offset: usize) -> usize {
        self.content
            .grapheme_indices(true)
            .rev()
            .find_map(|(index, _)| (index < offset).then_some(index))
            .unwrap_or(0)
    }

    fn next_boundary(&self, offset: usize) -> usize {
        self.content
            .grapheme_indices(true)
            .find_map(|(index, _)| (index > offset).then_some(index))
            .unwrap_or(self.content.len())
    }

    fn index_for_mouse_position(&self, position: Point<Pixels>) -> usize {
        let Some(bounds) = self.last_bounds else {
            return 0;
        };
        if position.y <= bounds.top() {
            return 0;
        }
        if position.y >= bounds.bottom() {
            return self.content.len();
        }
        let line_height = self.line_height();
        let line_index = ((f32::from(position.y - bounds.top()) / line_height).floor() as usize)
            .min(self.last_lines.len().saturating_sub(1));
        let Some(line) = self.last_lines.get(line_index) else {
            return 0;
        };
        line.range.start + line.layout.closest_index_for_x(position.x - bounds.left())
    }

    fn line_height(&self) -> f32 {
        self.theme
            .typography
            .resolve(TextStyleToken::Body)
            .line_height_px
    }

    fn offset_from_utf16(&self, offset: usize) -> usize {
        let mut utf8_offset = 0;
        let mut utf16_count = 0;
        for character in self.content.chars() {
            if utf16_count >= offset {
                break;
            }
            utf16_count += character.len_utf16();
            utf8_offset += character.len_utf8();
        }
        utf8_offset
    }

    fn offset_to_utf16(&self, offset: usize) -> usize {
        let mut utf16_offset = 0;
        let mut utf8_count = 0;
        for character in self.content.chars() {
            if utf8_count >= offset {
                break;
            }
            utf8_count += character.len_utf8();
            utf16_offset += character.len_utf16();
        }
        utf16_offset
    }

    fn range_to_utf16(&self, range: &Range<usize>) -> Range<usize> {
        self.offset_to_utf16(range.start)..self.offset_to_utf16(range.end)
    }

    fn range_from_utf16(&self, range: &Range<usize>) -> Range<usize> {
        self.offset_from_utf16(range.start)..self.offset_from_utf16(range.end)
    }

    fn emit_changed(&self) {
        self.sink.emit(UiEvent::ValueChanged {
            source: self.config.source.clone(),
            action: self.config.changed_action.clone(),
            value: self.content.to_string(),
        });
    }
}

impl EntityInputHandler for ComposerInput {
    fn text_for_range(
        &mut self,
        range_utf16: Range<usize>,
        actual_range: &mut Option<Range<usize>>,
        _: &mut Window,
        _: &mut Context<Self>,
    ) -> Option<String> {
        let range = self.range_from_utf16(&range_utf16);
        actual_range.replace(self.range_to_utf16(&range));
        Some(self.content[range].to_owned())
    }

    fn selected_text_range(
        &mut self,
        _: bool,
        _: &mut Window,
        _: &mut Context<Self>,
    ) -> Option<UTF16Selection> {
        Some(UTF16Selection {
            range: self.range_to_utf16(&self.selected_range),
            reversed: self.selection_reversed,
        })
    }

    fn marked_text_range(&self, _: &mut Window, _: &mut Context<Self>) -> Option<Range<usize>> {
        self.marked_range
            .as_ref()
            .map(|range| self.range_to_utf16(range))
    }

    fn unmark_text(&mut self, _: &mut Window, _: &mut Context<Self>) {
        self.marked_range = None;
    }

    fn replace_text_in_range(
        &mut self,
        range_utf16: Option<Range<usize>>,
        new_text: &str,
        _: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.config.disabled {
            return;
        }
        let range = range_utf16
            .as_ref()
            .map(|range| self.range_from_utf16(range))
            .or_else(|| self.marked_range.clone())
            .unwrap_or_else(|| self.selected_range.clone());
        let replacement = normalize_and_limit(
            new_text,
            self.config.multiline,
            MAX_INPUT_BYTES.saturating_sub(self.content.len() - (range.end - range.start)),
        );
        let mut next = String::with_capacity(
            self.content.len() - (range.end - range.start) + replacement.len(),
        );
        next.push_str(&self.content[..range.start]);
        next.push_str(&replacement);
        next.push_str(&self.content[range.end..]);
        let cursor = range.start + replacement.len();
        self.content = next.into();
        self.selected_range = cursor..cursor;
        self.selection_reversed = false;
        self.marked_range = None;
        self.emit_changed();
        cx.notify();
    }

    fn replace_and_mark_text_in_range(
        &mut self,
        range_utf16: Option<Range<usize>>,
        new_text: &str,
        new_selected_range_utf16: Option<Range<usize>>,
        _: &mut Window,
        cx: &mut Context<Self>,
    ) {
        if self.config.disabled {
            return;
        }
        let range = range_utf16
            .as_ref()
            .map(|range| self.range_from_utf16(range))
            .or_else(|| self.marked_range.clone())
            .unwrap_or_else(|| self.selected_range.clone());
        let replacement = normalize_and_limit(
            new_text,
            self.config.multiline,
            MAX_INPUT_BYTES.saturating_sub(self.content.len() - (range.end - range.start)),
        );
        let mut next = String::with_capacity(
            self.content.len() - (range.end - range.start) + replacement.len(),
        );
        next.push_str(&self.content[..range.start]);
        next.push_str(&replacement);
        next.push_str(&self.content[range.end..]);
        self.content = next.into();
        self.marked_range =
            (!replacement.is_empty()).then_some(range.start..range.start + replacement.len());
        self.selected_range = new_selected_range_utf16
            .as_ref()
            .map(|selection| self.range_from_utf16(selection))
            .map(|selection| range.start + selection.start..range.start + selection.end)
            .unwrap_or_else(|| {
                let cursor = range.start + replacement.len();
                cursor..cursor
            });
        self.emit_changed();
        cx.notify();
    }

    fn bounds_for_range(
        &mut self,
        range_utf16: Range<usize>,
        bounds: Bounds<Pixels>,
        _: &mut Window,
        _: &mut Context<Self>,
    ) -> Option<Bounds<Pixels>> {
        let range = self.range_from_utf16(&range_utf16);
        let line_index = self
            .last_lines
            .iter()
            .position(|line| range.start <= line.range.end)?;
        let line = &self.last_lines[line_index];
        let start = range.start.clamp(line.range.start, line.range.end) - line.range.start;
        let end = range.end.clamp(line.range.start, line.range.end) - line.range.start;
        let line_height = px(self.line_height());
        Some(Bounds::from_corners(
            point(
                bounds.left() + line.layout.x_for_index(start),
                bounds.top() + line_height * line_index,
            ),
            point(
                bounds.left() + line.layout.x_for_index(end),
                bounds.top() + line_height * (line_index + 1),
            ),
        ))
    }

    fn character_index_for_point(
        &mut self,
        point: Point<Pixels>,
        _: &mut Window,
        _: &mut Context<Self>,
    ) -> Option<usize> {
        Some(self.offset_to_utf16(self.index_for_mouse_position(point)))
    }
}

impl Focusable for ComposerInput {
    fn focus_handle(&self, _: &App) -> FocusHandle {
        self.focus_handle.clone()
    }
}

impl gpui::Render for ComposerInput {
    fn render(&mut self, _: &mut Window, cx: &mut Context<Self>) -> impl IntoElement {
        let focus_ring = color(&self.theme, ColorToken::FocusRing);
        let mut element = apply_text_token(
            div()
                .flex()
                .w_full()
                .min_w(px(0.))
                .max_w_full()
                .h(px(self.line_height() * f32::from(self.config.rows)
                    + f32::from(self.theme.density.space_md) * 2.))
                .overflow_hidden()
                .px(px(f32::from(self.theme.density.space_md)))
                .py(px(f32::from(self.theme.density.space_sm)))
                .border(px(f32::from(self.theme.density.border_control)))
                .border_color(color(&self.theme, ColorToken::Border))
                .rounded(px(f32::from(self.theme.density.radius_control)))
                .bg(color(&self.theme, ColorToken::Paper))
                .text_color(color(&self.theme, ColorToken::TextPrimaryDark)),
            TextStyleToken::Body,
            &self.theme,
        )
        .id(SharedString::from(format!(
            "input.{}",
            self.config.source.0
        )))
        .key_context("PuntyTextInput")
        .track_focus(&self.focus_handle)
        .tab_stop(!self.config.disabled)
        .role(if self.config.multiline {
            gpui::Role::MultilineTextInput
        } else {
            gpui::Role::TextInput
        })
        .accessibility_id(self.config.source.0.clone())
        .aria_label(self.config.accessible_label.clone())
        .aria_value(self.content.clone())
        .aria_placeholder(self.config.placeholder.clone())
        .cursor(if self.config.disabled {
            CursorStyle::Arrow
        } else {
            CursorStyle::IBeam
        })
        .focus_visible(move |style| style.border_4().border_color(focus_ring))
        .on_action(cx.listener(Self::backspace))
        .on_action(cx.listener(Self::delete))
        .on_action(cx.listener(Self::left))
        .on_action(cx.listener(Self::right))
        .on_action(cx.listener(Self::select_left))
        .on_action(cx.listener(Self::select_right))
        .on_action(cx.listener(Self::select_all))
        .on_action(cx.listener(Self::home))
        .on_action(cx.listener(Self::end))
        .on_action(cx.listener(Self::paste))
        .on_action(cx.listener(Self::cut))
        .on_action(cx.listener(Self::copy))
        .on_action(cx.listener(Self::submit))
        .on_action(cx.listener(Self::newline))
        .on_mouse_down(MouseButton::Left, cx.listener(Self::on_mouse_down))
        .on_mouse_up(MouseButton::Left, cx.listener(Self::on_mouse_up))
        .on_mouse_up_out(MouseButton::Left, cx.listener(Self::on_mouse_up))
        .on_mouse_move(cx.listener(Self::on_mouse_move))
        .child(TextEditorElement { input: cx.entity() });
        if self.config.disabled {
            element = element.opacity(0.55);
        }
        element
    }
}

struct TextEditorElement {
    input: Entity<ComposerInput>,
}

struct HitLine {
    range: Range<usize>,
    layout: ShapedLine,
}

struct PrepaintState {
    lines: Vec<HitLine>,
    cursor: Option<PaintQuad>,
    selections: Vec<PaintQuad>,
}

impl IntoElement for TextEditorElement {
    type Element = Self;

    fn into_element(self) -> Self::Element {
        self
    }
}

impl Element for TextEditorElement {
    type RequestLayoutState = ();
    type PrepaintState = PrepaintState;

    fn id(&self) -> Option<ElementId> {
        None
    }

    fn source_location(&self) -> Option<&'static core::panic::Location<'static>> {
        None
    }

    fn request_layout(
        &mut self,
        _: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        window: &mut Window,
        cx: &mut App,
    ) -> (LayoutId, Self::RequestLayoutState) {
        let input = self.input.read(cx);
        let mut style = Style::default();
        style.size.width = relative(1.).into();
        style.size.height = px(input.line_height() * f32::from(input.config.rows)).into();
        (window.request_layout(style, [], cx), ())
    }

    fn prepaint(
        &mut self,
        _: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        bounds: Bounds<Pixels>,
        _: &mut Self::RequestLayoutState,
        window: &mut Window,
        cx: &mut App,
    ) -> Self::PrepaintState {
        let input = self.input.read(cx);
        let content = input.content.to_string();
        let is_placeholder = content.is_empty();
        let source = if is_placeholder {
            input.config.placeholder.clone()
        } else {
            content.clone()
        };
        let all_ranges = if is_placeholder {
            std::iter::once(0..0).collect()
        } else {
            logical_line_ranges(&content)
        };
        let cursor_line = all_ranges
            .iter()
            .position(|range| input.cursor_offset() <= range.end)
            .unwrap_or_else(|| all_ranges.len().saturating_sub(1));
        let visible_rows = usize::from(input.config.rows);
        let first_visible = cursor_line.saturating_sub(visible_rows.saturating_sub(1));
        let logical_ranges = all_ranges
            .into_iter()
            .skip(first_visible)
            .take(visible_rows)
            .collect::<Vec<_>>();
        let text_style = window.text_style();
        let line_height = px(input.line_height());
        let mut lines = Vec::with_capacity(logical_ranges.len());
        let mut selections = Vec::new();
        let mut cursor_quad = None;

        for (line_index, range) in logical_ranges.into_iter().enumerate() {
            let text: SharedString = if is_placeholder {
                source.clone().into()
            } else {
                content[range.clone()].to_owned().into()
            };
            let text_color = if is_placeholder {
                color(&input.theme, ColorToken::TextMuted)
            } else {
                text_style.color
            };
            let run = TextRun {
                len: text.len(),
                font: text_style.font(),
                color: text_color,
                background_color: None,
                underline: None,
                strikethrough: None,
            };
            let font_size = text_style.font_size.to_pixels(window.rem_size());
            let layout = window
                .text_system()
                .shape_line(text, font_size, &[run], None);
            let top = bounds.top() + line_height * line_index;

            if !is_placeholder && !input.selected_range.is_empty() {
                let start = input.selected_range.start.clamp(range.start, range.end);
                let end = input.selected_range.end.clamp(range.start, range.end);
                if start < end
                    || (input.selected_range.start <= range.end
                        && input.selected_range.end > range.end)
                {
                    selections.push(fill(
                        Bounds::from_corners(
                            point(bounds.left() + layout.x_for_index(start - range.start), top),
                            point(
                                bounds.left() + layout.x_for_index(end - range.start),
                                top + line_height,
                            ),
                        ),
                        color(&input.theme, ColorToken::Selection),
                    ));
                }
            }

            if !is_placeholder
                && input.selected_range.is_empty()
                && cursor_belongs_to_line(input.cursor_offset(), &range, line_index, &content)
            {
                let local = input.cursor_offset().clamp(range.start, range.end) - range.start;
                cursor_quad = Some(fill(
                    Bounds::new(
                        point(bounds.left() + layout.x_for_index(local), top),
                        size(px(2.), line_height),
                    ),
                    color(&input.theme, ColorToken::TextPrimaryDark),
                ));
            }
            lines.push(HitLine { range, layout });
        }

        PrepaintState {
            lines,
            cursor: cursor_quad,
            selections,
        }
    }

    fn paint(
        &mut self,
        _: Option<&GlobalElementId>,
        _: Option<&InspectorElementId>,
        bounds: Bounds<Pixels>,
        _: &mut Self::RequestLayoutState,
        prepaint: &mut Self::PrepaintState,
        window: &mut Window,
        cx: &mut App,
    ) {
        let focus_handle = self.input.read(cx).focus_handle.clone();
        window.handle_input(
            &focus_handle,
            ElementInputHandler::new(bounds, self.input.clone()),
            cx,
        );
        for selection in prepaint.selections.drain(..) {
            window.paint_quad(selection);
        }
        let line_height = px(self.input.read(cx).line_height());
        for (index, line) in prepaint.lines.iter().enumerate() {
            let _ = line.layout.paint(
                point(bounds.left(), bounds.top() + line_height * index),
                line_height,
                TextAlign::Left,
                None,
                window,
                cx,
            );
        }
        if focus_handle.is_focused(window)
            && let Some(cursor) = prepaint.cursor.take()
        {
            window.paint_quad(cursor);
        }
        let lines = std::mem::take(&mut prepaint.lines);
        self.input.update(cx, |input, _| {
            input.last_lines = lines;
            input.last_bounds = Some(bounds);
        });
    }
}

fn logical_line_ranges(content: &str) -> Vec<Range<usize>> {
    let mut ranges = Vec::new();
    let mut start = 0;
    for (index, _) in content.match_indices('\n') {
        ranges.push(start..index);
        start = index + 1;
    }
    ranges.push(start..content.len());
    ranges
}

fn cursor_belongs_to_line(
    cursor: usize,
    range: &Range<usize>,
    _line_index: usize,
    _content: &str,
) -> bool {
    cursor >= range.start && cursor <= range.end
}

fn clamp_to_boundary(content: &str, mut offset: usize) -> usize {
    offset = offset.min(content.len());
    while offset > 0 && !content.is_char_boundary(offset) {
        offset -= 1;
    }
    offset
}

fn normalize_and_limit(text: &str, multiline: bool, byte_limit: usize) -> String {
    let normalized = if multiline {
        text.replace("\r\n", "\n").replace('\r', "\n")
    } else {
        text.replace("\r\n", "\n").replace(['\r', '\n'], " ")
    };
    if normalized.len() <= byte_limit {
        return normalized;
    }
    let mut end = byte_limit.min(normalized.len());
    while end > 0 && !normalized.is_char_boundary(end) {
        end -= 1;
    }
    normalized[..end].to_owned()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ExternalValueChange {
    Unchanged,
    Acknowledged,
    Replace,
}

fn classify_external_value(
    last_external_value: &str,
    local_content: &str,
    next_external_value: &str,
) -> ExternalValueChange {
    if next_external_value == last_external_value {
        ExternalValueChange::Unchanged
    } else if next_external_value == local_content {
        ExternalValueChange::Acknowledged
    } else {
        ExternalValueChange::Replace
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn line_ranges_preserve_empty_trailing_line() {
        assert_eq!(logical_line_ranges("a\nb\n"), vec![0..1, 2..3, 4..4]);
    }

    #[test]
    fn single_line_input_normalizes_line_breaks() {
        assert_eq!(normalize_and_limit("a\r\nb\nc", false, 64), "a b c");
    }

    #[test]
    fn byte_limit_keeps_utf8_boundary() {
        assert_eq!(normalize_and_limit("a💜b", true, 4), "a");
        assert_eq!(normalize_and_limit("a💜b", true, 5), "a💜");
    }

    #[test]
    fn controlled_acknowledgement_does_not_replace_local_editor_state() {
        assert_eq!(
            classify_external_value("before", "typed", "typed"),
            ExternalValueChange::Acknowledged
        );
        assert_eq!(
            classify_external_value("before", "typed", "before"),
            ExternalValueChange::Unchanged
        );
        assert_eq!(
            classify_external_value("before", "typed", "server replacement"),
            ExternalValueChange::Replace
        );
    }

    #[test]
    fn select_all_has_macos_and_linux_windows_key_equivalents() {
        assert_eq!(SELECT_ALL_KEY_EQUIVALENTS, ["cmd-a", "ctrl-a"]);
    }
}
