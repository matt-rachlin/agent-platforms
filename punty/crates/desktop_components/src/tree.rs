use std::collections::HashSet;

use desktop_theme::{
    BorderToken, ColorToken, ControlSize, RadiusToken, SpaceToken, TextStyleToken,
};
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(transparent)]
pub struct UiId(pub String);

impl UiId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    pub fn is_valid(&self) -> bool {
        !self.0.trim().is_empty()
            && self
                .0
                .chars()
                .all(|character| character.is_ascii_alphanumeric() || "._:-/".contains(character))
    }
}

impl From<&str> for UiId {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

impl From<String> for UiId {
    fn from(value: String) -> Self {
        Self::new(value)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(transparent)]
pub struct UiActionId(pub String);

impl UiActionId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    pub fn is_valid(&self) -> bool {
        UiId(self.0.clone()).is_valid()
    }
}

impl From<&str> for UiActionId {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

impl From<String> for UiActionId {
    fn from(value: String) -> Self {
        Self::new(value)
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UiRole {
    #[default]
    Generic,
    Application,
    Region,
    Heading,
    Label,
    Button,
    ComboBox,
    TextInput,
    List,
    ListItem,
    Status,
    Alert,
    Separator,
    Image,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiSemantics {
    pub role: UiRole,
    pub label: Option<String>,
    pub description: Option<String>,
    pub selected: Option<bool>,
    pub expanded: Option<bool>,
    pub disabled: bool,
    pub decorative: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UiLength {
    #[default]
    Auto,
    Fill,
    Px(u16),
    Percent(u8),
}

/// Initial main-axis size used by flex layout.
///
/// Weighted workbench children must use [`UiFlexBasis::Zero`]. Without it, a
/// child whose width or height is [`UiLength::Fill`] contributes a 100% flex
/// base before grow weights are applied, making unequal split ratios collapse
/// toward equal-sized panes.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UiFlexBasis {
    #[default]
    Auto,
    Zero,
    Px(u16),
    Percent(u8),
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MainAxisAlignment {
    #[default]
    Start,
    Center,
    End,
    SpaceBetween,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CrossAxisAlignment {
    #[default]
    Stretch,
    Start,
    Center,
    End,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiInsets {
    pub top: SpaceToken,
    pub right: SpaceToken,
    pub bottom: SpaceToken,
    pub left: SpaceToken,
}

impl UiInsets {
    pub const fn all(value: SpaceToken) -> Self {
        Self {
            top: value,
            right: value,
            bottom: value,
            left: value,
        }
    }

    pub const fn symmetric(vertical: SpaceToken, horizontal: SpaceToken) -> Self {
        Self {
            top: vertical,
            right: horizontal,
            bottom: vertical,
            left: horizontal,
        }
    }
}

impl Default for UiInsets {
    fn default() -> Self {
        Self::all(SpaceToken::None)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiBorder {
    pub width: BorderToken,
    pub color: ColorToken,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct UiStyle {
    pub background: Option<ColorToken>,
    pub foreground: Option<ColorToken>,
    pub border: Option<UiBorder>,
    pub radius: RadiusToken,
    pub padding: UiInsets,
    pub gap: SpaceToken,
    pub width: UiLength,
    pub height: UiLength,
    pub min_width: Option<u16>,
    pub min_height: Option<u16>,
    pub flex_basis: UiFlexBasis,
    pub grow: u8,
    /// Explicit flex-shrink weight. `None` retains the primitive's native
    /// policy; weighted children default to a shrink weight of one in the
    /// framework adapter.
    pub shrink: Option<u8>,
    pub main_axis_alignment: MainAxisAlignment,
    pub cross_axis_alignment: CrossAxisAlignment,
    pub text_style: Option<TextStyleToken>,
}

impl Default for UiStyle {
    fn default() -> Self {
        Self {
            background: None,
            foreground: None,
            border: None,
            radius: RadiusToken::Square,
            padding: UiInsets::default(),
            gap: SpaceToken::None,
            width: UiLength::Auto,
            height: UiLength::Auto,
            min_width: None,
            min_height: None,
            flex_basis: UiFlexBasis::Auto,
            grow: 0,
            shrink: None,
            main_axis_alignment: MainAxisAlignment::Start,
            cross_axis_alignment: CrossAxisAlignment::Stretch,
            text_style: None,
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ButtonVariant {
    #[default]
    Primary,
    Secondary,
    Danger,
    Ghost,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BadgeTone {
    #[default]
    Neutral,
    Info,
    Success,
    Warning,
    Danger,
    Root,
    Auxiliary,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScrollAxis {
    Horizontal,
    #[default]
    Vertical,
    Both,
}

/// Presentation-only policy for scroll regions whose newest content is at the
/// logical end. Manual regions preserve their offset; end-following regions
/// stay pinned only until the operator deliberately scrolls away.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ScrollFollowMode {
    #[default]
    Manual,
    End,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SelectOption {
    pub value: String,
    pub label: String,
    pub disabled: bool,
}

impl SelectOption {
    pub fn new(value: impl Into<String>, label: impl Into<String>) -> Self {
        Self {
            value: value.into(),
            label: label.into(),
            disabled: false,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum UiNodeKind {
    Text {
        text: String,
    },
    Row {
        children: Vec<UiNode>,
    },
    Column {
        children: Vec<UiNode>,
    },
    Panel {
        title: String,
        subtitle: Option<String>,
        header_actions: Vec<UiNode>,
        children: Vec<UiNode>,
    },
    List {
        items: Vec<UiNode>,
    },
    Badge {
        label: String,
        tone: BadgeTone,
    },
    Button {
        label: String,
        icon: Option<String>,
        action: UiActionId,
        variant: ButtonVariant,
        size: ControlSize,
        disabled: bool,
    },
    Select {
        value: String,
        options: Vec<SelectOption>,
        action: UiActionId,
        disabled: bool,
    },
    TextInput {
        value: String,
        placeholder: String,
        action: UiActionId,
        submit_action: Option<UiActionId>,
        multiline: bool,
        rows: u8,
        disabled: bool,
    },
    Scroll {
        axis: ScrollAxis,
        #[serde(default)]
        follow: ScrollFollowMode,
        child: Box<UiNode>,
    },
    Icon {
        icon: String,
        size: u16,
    },
    Spacer,
    Divider,
}

impl UiNodeKind {
    pub const fn name(&self) -> &'static str {
        match self {
            Self::Text { .. } => "text",
            Self::Row { .. } => "row",
            Self::Column { .. } => "column",
            Self::Panel { .. } => "panel",
            Self::List { .. } => "list",
            Self::Badge { .. } => "badge",
            Self::Button { .. } => "button",
            Self::Select { .. } => "select",
            Self::TextInput { .. } => "text_input",
            Self::Scroll { .. } => "scroll",
            Self::Icon { .. } => "icon",
            Self::Spacer => "spacer",
            Self::Divider => "divider",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiNode {
    pub id: Option<UiId>,
    pub kind: UiNodeKind,
    #[serde(default)]
    pub style: UiStyle,
    #[serde(default)]
    pub semantics: UiSemantics,
}

impl UiNode {
    pub fn new(kind: UiNodeKind) -> Self {
        Self {
            id: None,
            kind,
            style: UiStyle::default(),
            semantics: UiSemantics::default(),
        }
    }

    pub fn with_id(mut self, id: impl Into<UiId>) -> Self {
        self.id = Some(id.into());
        self
    }

    pub fn with_style(mut self, style: UiStyle) -> Self {
        self.style = style;
        self
    }

    pub fn with_description(mut self, description: impl Into<String>) -> Self {
        self.semantics.description = Some(description.into());
        self
    }

    pub fn with_semantics(mut self, semantics: UiSemantics) -> Self {
        self.semantics = semantics;
        self
    }

    pub fn with_role(mut self, role: UiRole) -> Self {
        self.semantics.role = role;
        self
    }

    pub fn with_accessible_label(mut self, label: impl Into<String>) -> Self {
        self.semantics.label = Some(label.into());
        self
    }

    pub fn text(text: impl Into<String>) -> Self {
        Self {
            semantics: UiSemantics {
                role: UiRole::Label,
                ..UiSemantics::default()
            },
            ..Self::new(UiNodeKind::Text { text: text.into() })
        }
    }

    pub fn row(children: Vec<Self>) -> Self {
        Self {
            style: UiStyle {
                gap: SpaceToken::Sm,
                min_width: Some(0),
                min_height: Some(0),
                ..UiStyle::default()
            },
            ..Self::new(UiNodeKind::Row { children })
        }
    }

    pub fn column(children: Vec<Self>) -> Self {
        Self {
            style: UiStyle {
                gap: SpaceToken::Sm,
                min_width: Some(0),
                min_height: Some(0),
                ..UiStyle::default()
            },
            ..Self::new(UiNodeKind::Column { children })
        }
    }

    pub fn panel(
        id: impl Into<UiId>,
        title: impl Into<String>,
        subtitle: Option<String>,
        children: Vec<Self>,
    ) -> Self {
        let title = title.into();
        Self {
            id: Some(id.into()),
            kind: UiNodeKind::Panel {
                title: title.clone(),
                subtitle,
                header_actions: Vec::new(),
                children,
            },
            style: UiStyle {
                background: Some(ColorToken::Panel),
                foreground: Some(ColorToken::TextPrimaryLight),
                border: Some(UiBorder {
                    width: BorderToken::Panel,
                    color: ColorToken::Border,
                }),
                width: UiLength::Fill,
                min_width: Some(0),
                min_height: Some(0),
                ..UiStyle::default()
            },
            semantics: UiSemantics {
                role: UiRole::Region,
                label: Some(title),
                ..UiSemantics::default()
            },
        }
    }

    pub fn list(id: impl Into<UiId>, label: impl Into<String>, items: Vec<Self>) -> Self {
        let label = label.into();
        let items = items
            .into_iter()
            .map(|mut item| {
                if item.semantics.role == UiRole::Generic {
                    item.semantics.role = UiRole::ListItem;
                }
                item
            })
            .collect();
        Self {
            id: Some(id.into()),
            kind: UiNodeKind::List { items },
            style: UiStyle {
                gap: SpaceToken::Sm,
                width: UiLength::Fill,
                min_width: Some(0),
                min_height: Some(0),
                flex_basis: UiFlexBasis::Zero,
                grow: 1,
                shrink: Some(1),
                ..UiStyle::default()
            },
            semantics: UiSemantics {
                role: UiRole::List,
                label: Some(label),
                ..UiSemantics::default()
            },
        }
    }

    pub fn badge(label: impl Into<String>, tone: BadgeTone) -> Self {
        let label = label.into();
        Self {
            kind: UiNodeKind::Badge {
                label: label.clone(),
                tone,
            },
            style: UiStyle::default(),
            semantics: UiSemantics {
                role: UiRole::Status,
                label: Some(label),
                ..UiSemantics::default()
            },
            id: None,
        }
    }

    pub fn button(
        id: impl Into<UiId>,
        label: impl Into<String>,
        action: impl Into<UiActionId>,
    ) -> Self {
        let label = label.into();
        Self {
            id: Some(id.into()),
            kind: UiNodeKind::Button {
                label: label.clone(),
                icon: None,
                action: action.into(),
                variant: ButtonVariant::Primary,
                size: ControlSize::Regular,
                disabled: false,
            },
            style: UiStyle::default(),
            semantics: UiSemantics {
                role: UiRole::Button,
                label: Some(label),
                ..UiSemantics::default()
            },
        }
    }

    pub fn select(
        id: impl Into<UiId>,
        label: impl Into<String>,
        value: impl Into<String>,
        options: Vec<SelectOption>,
        action: impl Into<UiActionId>,
    ) -> Self {
        let label = label.into();
        Self {
            id: Some(id.into()),
            kind: UiNodeKind::Select {
                value: value.into(),
                options,
                action: action.into(),
                disabled: false,
            },
            style: UiStyle::default(),
            semantics: UiSemantics {
                role: UiRole::ComboBox,
                label: Some(label),
                ..UiSemantics::default()
            },
        }
    }

    pub fn text_input(
        id: impl Into<UiId>,
        label: impl Into<String>,
        value: impl Into<String>,
        placeholder: impl Into<String>,
        action: impl Into<UiActionId>,
    ) -> Self {
        let label = label.into();
        Self {
            id: Some(id.into()),
            kind: UiNodeKind::TextInput {
                value: value.into(),
                placeholder: placeholder.into(),
                action: action.into(),
                submit_action: None,
                multiline: false,
                rows: 1,
                disabled: false,
            },
            style: UiStyle::default(),
            semantics: UiSemantics {
                role: UiRole::TextInput,
                label: Some(label),
                ..UiSemantics::default()
            },
        }
    }

    pub fn composer(
        id: impl Into<UiId>,
        label: impl Into<String>,
        value: impl Into<String>,
        placeholder: impl Into<String>,
        changed_action: impl Into<UiActionId>,
        submit_action: impl Into<UiActionId>,
    ) -> Self {
        let mut input = Self::text_input(id, label, value, placeholder, changed_action);
        if let UiNodeKind::TextInput {
            multiline,
            rows,
            submit_action: slot,
            ..
        } = &mut input.kind
        {
            *multiline = true;
            *rows = 4;
            *slot = Some(submit_action.into());
        }
        input
    }

    pub fn scroll(axis: ScrollAxis, child: Self) -> Self {
        Self::scroll_with_follow(axis, ScrollFollowMode::End, child)
    }

    pub fn scroll_manual(axis: ScrollAxis, child: Self) -> Self {
        Self::scroll_with_follow(axis, ScrollFollowMode::Manual, child)
    }

    pub fn scroll_with_follow(axis: ScrollAxis, follow: ScrollFollowMode, child: Self) -> Self {
        Self {
            style: UiStyle {
                width: UiLength::Fill,
                min_width: Some(0),
                min_height: Some(0),
                flex_basis: UiFlexBasis::Zero,
                grow: 1,
                shrink: Some(1),
                ..UiStyle::default()
            },
            ..Self::new(UiNodeKind::Scroll {
                axis,
                follow,
                child: Box::new(child),
            })
        }
    }

    pub fn icon(icon: impl Into<String>, accessible_name: impl Into<String>, size: u16) -> Self {
        Self {
            id: None,
            kind: UiNodeKind::Icon {
                icon: icon.into(),
                size,
            },
            style: UiStyle::default(),
            semantics: UiSemantics {
                role: UiRole::Image,
                label: Some(accessible_name.into()),
                ..UiSemantics::default()
            },
        }
    }

    /// Resolves an author-provided stable ID through every container kind.
    /// This is the common lookup primitive for accessibility and deterministic
    /// interaction drivers; callers never need layout coordinates.
    pub fn find_by_id(&self, id: &UiId) -> Option<&Self> {
        if self.id.as_ref() == Some(id) {
            return Some(self);
        }
        match &self.kind {
            UiNodeKind::Row { children } | UiNodeKind::Column { children } => {
                children.iter().find_map(|child| child.find_by_id(id))
            }
            UiNodeKind::Panel {
                header_actions,
                children,
                ..
            } => header_actions
                .iter()
                .chain(children.iter())
                .find_map(|child| child.find_by_id(id)),
            UiNodeKind::List { items } => items.iter().find_map(|child| child.find_by_id(id)),
            UiNodeKind::Scroll { child, .. } => child.find_by_id(id),
            _ => None,
        }
    }

    pub fn validate(&self) -> Result<(), UiTreeValidationError> {
        let mut ids = HashSet::new();
        self.validate_at("root", 0, &mut ids)
    }

    fn validate_at(
        &self,
        path: &str,
        depth: usize,
        ids: &mut HashSet<String>,
    ) -> Result<(), UiTreeValidationError> {
        if depth > 128 {
            return Err(UiTreeValidationError::DepthExceeded);
        }
        if let Some(id) = &self.id {
            if !id.is_valid() {
                return Err(UiTreeValidationError::InvalidId(id.clone()));
            }
            if !ids.insert(id.0.clone()) {
                return Err(UiTreeValidationError::DuplicateId(id.clone()));
            }
        }

        let interactive = matches!(
            self.kind,
            UiNodeKind::Button { .. } | UiNodeKind::Select { .. } | UiNodeKind::TextInput { .. }
        );
        if interactive && self.id.is_none() {
            return Err(UiTreeValidationError::MissingInteractiveId {
                path: path.into(),
                kind: self.kind.name(),
            });
        }
        if interactive
            && self
                .semantics
                .label
                .as_ref()
                .is_none_or(|label| label.trim().is_empty())
        {
            return Err(UiTreeValidationError::MissingAccessibleLabel {
                path: path.into(),
                kind: self.kind.name(),
            });
        }

        for (axis, length) in [("width", self.style.width), ("height", self.style.height)] {
            if let UiLength::Percent(value) = length
                && value > 100
            {
                return Err(UiTreeValidationError::PercentOutOfRange {
                    path: path.into(),
                    axis,
                    value,
                });
            }
        }
        if let UiFlexBasis::Percent(value) = self.style.flex_basis
            && value > 100
        {
            return Err(UiTreeValidationError::PercentOutOfRange {
                path: path.into(),
                axis: "flex basis",
                value,
            });
        }

        match &self.kind {
            UiNodeKind::Button { action, .. }
            | UiNodeKind::Select { action, .. }
            | UiNodeKind::TextInput { action, .. }
                if !action.is_valid() =>
            {
                return Err(UiTreeValidationError::InvalidAction(action.clone()));
            }
            UiNodeKind::TextInput {
                submit_action: Some(action),
                ..
            } if !action.is_valid() => {
                return Err(UiTreeValidationError::InvalidAction(action.clone()));
            }
            UiNodeKind::Select { value, options, .. }
                if !options.is_empty() && !options.iter().any(|option| option.value == *value) =>
            {
                return Err(UiTreeValidationError::UnknownSelection {
                    path: path.into(),
                    value: value.clone(),
                });
            }
            UiNodeKind::Select { options, .. }
                if options.is_empty() || options.iter().all(|option| option.disabled) =>
            {
                return Err(UiTreeValidationError::NoEnabledSelectOptions { path: path.into() });
            }
            UiNodeKind::Select { options, .. } => {
                let mut values = HashSet::new();
                for option in options {
                    if option.value.trim().is_empty() || option.label.trim().is_empty() {
                        return Err(UiTreeValidationError::InvalidSelectOption {
                            path: path.into(),
                        });
                    }
                    if !values.insert(&option.value) {
                        return Err(UiTreeValidationError::DuplicateSelectOption {
                            path: path.into(),
                            value: option.value.clone(),
                        });
                    }
                }
            }
            UiNodeKind::TextInput {
                multiline, rows, ..
            } if *rows == 0 || *rows > 32 || (!*multiline && *rows != 1) => {
                return Err(UiTreeValidationError::InvalidTextInputRows {
                    path: path.into(),
                    rows: *rows,
                    multiline: *multiline,
                });
            }
            UiNodeKind::Icon { icon, size }
                if icon.trim().is_empty() || *size == 0 || *size > 256 =>
            {
                return Err(UiTreeValidationError::InvalidIcon { path: path.into() });
            }
            UiNodeKind::Icon { .. }
                if !self.semantics.decorative
                    && self
                        .semantics
                        .label
                        .as_ref()
                        .is_none_or(|label| label.trim().is_empty()) =>
            {
                return Err(UiTreeValidationError::MissingAccessibleLabel {
                    path: path.into(),
                    kind: self.kind.name(),
                });
            }
            _ => {}
        }

        for (index, child) in self.children().enumerate() {
            child.validate_at(&format!("{path}/{index}"), depth + 1, ids)?;
        }
        Ok(())
    }

    pub fn children(&self) -> Box<dyn Iterator<Item = &Self> + '_> {
        match &self.kind {
            UiNodeKind::Row { children }
            | UiNodeKind::Column { children }
            | UiNodeKind::List { items: children } => Box::new(children.iter()),
            UiNodeKind::Panel {
                header_actions,
                children,
                ..
            } => Box::new(header_actions.iter().chain(children.iter())),
            UiNodeKind::Scroll { child, .. } => Box::new(std::iter::once(child.as_ref())),
            _ => Box::new(std::iter::empty()),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum UiTreeValidationError {
    DepthExceeded,
    InvalidId(UiId),
    DuplicateId(UiId),
    MissingInteractiveId {
        path: String,
        kind: &'static str,
    },
    MissingAccessibleLabel {
        path: String,
        kind: &'static str,
    },
    InvalidAction(UiActionId),
    UnknownSelection {
        path: String,
        value: String,
    },
    NoEnabledSelectOptions {
        path: String,
    },
    InvalidSelectOption {
        path: String,
    },
    DuplicateSelectOption {
        path: String,
        value: String,
    },
    InvalidTextInputRows {
        path: String,
        rows: u8,
        multiline: bool,
    },
    InvalidIcon {
        path: String,
    },
    PercentOutOfRange {
        path: String,
        axis: &'static str,
        value: u8,
    },
}

impl std::fmt::Display for UiTreeValidationError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::DepthExceeded => formatter.write_str("UI tree exceeds 128 levels"),
            Self::InvalidId(id) => write!(formatter, "invalid UI ID {}", id.as_str()),
            Self::DuplicateId(id) => write!(formatter, "duplicate UI ID {}", id.as_str()),
            Self::MissingInteractiveId { path, kind } => {
                write!(formatter, "{kind} at {path} needs a stable ID")
            }
            Self::MissingAccessibleLabel { path, kind } => {
                write!(formatter, "{kind} at {path} needs an accessible label")
            }
            Self::InvalidAction(action) => {
                write!(formatter, "invalid UI action ID {}", action.as_str())
            }
            Self::UnknownSelection { path, value } => {
                write!(formatter, "select at {path} has unknown value {value}")
            }
            Self::NoEnabledSelectOptions { path } => {
                write!(formatter, "select at {path} needs an enabled option")
            }
            Self::InvalidSelectOption { path } => {
                write!(
                    formatter,
                    "select at {path} has an empty option value or label"
                )
            }
            Self::DuplicateSelectOption { path, value } => {
                write!(formatter, "select at {path} repeats option value {value}")
            }
            Self::InvalidTextInputRows {
                path,
                rows,
                multiline,
            } => write!(
                formatter,
                "text input at {path} has invalid rows={rows} for multiline={multiline}"
            ),
            Self::InvalidIcon { path } => {
                write!(
                    formatter,
                    "icon at {path} needs a non-empty ID and size 1 through 256"
                )
            }
            Self::PercentOutOfRange { path, axis, value } => write!(
                formatter,
                "{axis} percentage at {path} must be at most 100, got {value}"
            ),
        }
    }
}

impl std::error::Error for UiTreeValidationError {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_stable_ids_are_rejected() {
        let tree = UiNode::column(vec![
            UiNode::button("same", "First", "first"),
            UiNode::button("same", "Second", "second"),
        ]);
        assert_eq!(
            tree.validate(),
            Err(UiTreeValidationError::DuplicateId(UiId::from("same")))
        );
    }

    #[test]
    fn serialization_round_trip_preserves_action_contract() {
        let tree = UiNode::composer(
            "composer",
            "Message",
            "hello",
            "Ask the active agent…",
            "composer.changed",
            "composer.submit",
        );
        let json = serde_json::to_string(&tree).unwrap();
        let decoded: UiNode = serde_json::from_str(&json).unwrap();
        assert_eq!(decoded, tree);
        assert_eq!(decoded.validate(), Ok(()));
    }

    #[test]
    fn malformed_primitive_values_fail_before_rendering() {
        let select = UiNode::select("select", "Model", "x", Vec::new(), "select.changed");
        assert!(matches!(
            select.validate(),
            Err(UiTreeValidationError::NoEnabledSelectOptions { .. })
        ));

        let input = UiNode::new(UiNodeKind::TextInput {
            value: String::new(),
            placeholder: String::new(),
            action: UiActionId::from("input.changed"),
            submit_action: None,
            multiline: false,
            rows: 4,
            disabled: false,
        })
        .with_id("input")
        .with_accessible_label("Input");
        assert!(matches!(
            input.validate(),
            Err(UiTreeValidationError::InvalidTextInputRows { .. })
        ));
    }

    #[test]
    fn layout_constructors_supply_compact_safe_defaults() {
        let row = UiNode::row(Vec::new());
        assert_eq!(row.style.gap, SpaceToken::Sm);
        assert_eq!(row.style.min_width, Some(0));
        assert_eq!(row.style.min_height, Some(0));

        let list = UiNode::list("items", "Items", Vec::new());
        assert_eq!(list.style.width, UiLength::Fill);
        assert_eq!(list.style.flex_basis, UiFlexBasis::Zero);
        assert_eq!(list.style.grow, 1);
        assert_eq!(list.style.shrink, Some(1));

        let panel = UiNode::panel("panel", "Panel", None, Vec::new());
        assert_eq!(panel.style.width, UiLength::Fill);
        assert_eq!(panel.style.height, UiLength::Auto);

        let following = UiNode::scroll(ScrollAxis::Vertical, UiNode::text("latest"));
        let UiNodeKind::Scroll { follow, .. } = following.kind else {
            panic!("scroll constructor must emit a scroll primitive");
        };
        assert_eq!(follow, ScrollFollowMode::End);

        let manual = UiNode::scroll_manual(ScrollAxis::Both, UiNode::text("canvas"));
        let UiNodeKind::Scroll { follow, .. } = manual.kind else {
            panic!("manual scroll constructor must emit a scroll primitive");
        };
        assert_eq!(follow, ScrollFollowMode::Manual);
    }

    #[test]
    fn weighted_fill_nodes_use_a_zero_flex_basis() {
        let list = UiNode::list("list", "List", Vec::new());
        let scroll = UiNode::scroll(ScrollAxis::Vertical, UiNode::text("body"));

        for node in [list, scroll] {
            assert_eq!(node.style.width, UiLength::Fill);
            assert_eq!(node.style.flex_basis, UiFlexBasis::Zero);
            assert_eq!(node.style.grow, 1);
            assert_eq!(node.style.shrink, Some(1));
        }
    }

    #[test]
    fn invalid_flex_basis_percentage_is_rejected() {
        let node = UiNode::text("bad basis").with_style(UiStyle {
            flex_basis: UiFlexBasis::Percent(101),
            ..UiStyle::default()
        });

        assert!(matches!(
            node.validate(),
            Err(UiTreeValidationError::PercentOutOfRange {
                axis: "flex basis",
                value: 101,
                ..
            })
        ));
    }

    #[test]
    fn stable_id_lookup_traverses_header_list_and_scroll_containers() {
        let target = UiNode::button("target", "Target", "target.activate");
        let mut panel = UiNode::panel(
            "panel",
            "Panel",
            None,
            vec![UiNode::scroll_manual(
                ScrollAxis::Vertical,
                UiNode::list("list", "List", vec![target]),
            )],
        );
        let UiNodeKind::Panel { header_actions, .. } = &mut panel.kind else {
            unreachable!();
        };
        header_actions.push(UiNode::button("header", "Header", "header.activate"));

        assert_eq!(
            panel
                .find_by_id(&UiId::from("target"))
                .and_then(|node| node.semantics.label.as_deref()),
            Some("Target")
        );
        assert!(panel.find_by_id(&UiId::from("header")).is_some());
        assert!(panel.find_by_id(&UiId::from("missing")).is_none());
    }
}
