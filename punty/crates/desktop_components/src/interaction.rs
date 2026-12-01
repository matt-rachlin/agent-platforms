use serde::{Deserialize, Serialize};

use crate::{UiId, UiNode, UiNodeKind, UiRole};

pub const UI_INTERACTION_PROTOCOL_VERSION: u16 = 1;
pub const MAX_UI_INTERACTION_TEXT_BYTES: usize = 2 * 1024 * 1024;

/// A deterministic, framework-neutral operator interaction used by native UI
/// tests and compositor workflows. Production code does not need to expose an
/// automation transport; adapters may opt in at their trust boundary.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum UiInteraction {
    /// Activate or focus the interactive node with this stable ID.
    Click { target: UiId },
    /// Type into a text input. `replace=true` selects the existing value first.
    Type {
        target: UiId,
        text: String,
        #[serde(default)]
        replace: bool,
    },
    /// Dispatch one GPUI-format keystroke, such as `alt-3` or `ctrl-j`.
    Key { keystroke: String },
    /// Read a stable target without changing application state.
    Inspect { target: UiId },
}

impl UiInteraction {
    pub fn validate(&self) -> Result<(), UiInteractionValidationError> {
        match self {
            Self::Click { target } | Self::Inspect { target } => validate_target(target),
            Self::Type { target, text, .. } => {
                validate_target(target)?;
                if text.len() > MAX_UI_INTERACTION_TEXT_BYTES {
                    return Err(UiInteractionValidationError::TextTooLarge {
                        bytes: text.len(),
                        maximum: MAX_UI_INTERACTION_TEXT_BYTES,
                    });
                }
                Ok(())
            }
            Self::Key { keystroke } => {
                let trimmed = keystroke.trim();
                if trimmed.is_empty()
                    || trimmed.len() > 64
                    || trimmed.chars().any(char::is_whitespace)
                {
                    return Err(UiInteractionValidationError::InvalidKeystroke);
                }
                Ok(())
            }
        }
    }
}

fn validate_target(target: &UiId) -> Result<(), UiInteractionValidationError> {
    if target.is_valid() {
        Ok(())
    } else {
        Err(UiInteractionValidationError::InvalidTarget(target.clone()))
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiInteractionRequest {
    pub version: u16,
    pub sequence: u64,
    pub interaction: UiInteraction,
}

impl UiInteractionRequest {
    pub fn new(sequence: u64, interaction: UiInteraction) -> Self {
        Self {
            version: UI_INTERACTION_PROTOCOL_VERSION,
            sequence,
            interaction,
        }
    }

    pub fn validate(&self) -> Result<(), UiInteractionValidationError> {
        if self.version != UI_INTERACTION_PROTOCOL_VERSION {
            return Err(UiInteractionValidationError::UnsupportedVersion(
                self.version,
            ));
        }
        self.interaction.validate()
    }

    pub fn from_json_slice(bytes: &[u8]) -> Result<Self, String> {
        serde_json::from_slice(bytes).map_err(|error| format!("invalid interaction JSON: {error}"))
    }

    pub fn to_json_line(&self) -> Result<Vec<u8>, String> {
        json_line(self)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiInteractionResponse {
    pub version: u16,
    pub sequence: u64,
    pub success: bool,
    pub tree_revision: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub target: Option<UiTargetSnapshot>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

impl UiInteractionResponse {
    pub fn success(sequence: u64, tree_revision: u64, target: Option<UiTargetSnapshot>) -> Self {
        Self {
            version: UI_INTERACTION_PROTOCOL_VERSION,
            sequence,
            success: true,
            tree_revision,
            target,
            error: None,
        }
    }

    pub fn failure(sequence: u64, tree_revision: u64, error: impl Into<String>) -> Self {
        Self {
            version: UI_INTERACTION_PROTOCOL_VERSION,
            sequence,
            success: false,
            tree_revision,
            target: None,
            error: Some(error.into()),
        }
    }

    pub fn from_json_slice(bytes: &[u8]) -> Result<Self, String> {
        serde_json::from_slice(bytes)
            .map_err(|error| format!("invalid interaction response JSON: {error}"))
    }

    pub fn to_json_line(&self) -> Result<Vec<u8>, String> {
        json_line(self)
    }
}

fn json_line(value: &impl Serialize) -> Result<Vec<u8>, String> {
    let mut encoded = serde_json::to_vec(value)
        .map_err(|error| format!("failed to serialize UI interaction: {error}"))?;
    encoded.push(b'\n');
    Ok(encoded)
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiTargetSnapshot {
    pub id: UiId,
    pub kind: String,
    pub role: UiRole,
    pub label: Option<String>,
    pub disabled: bool,
    pub value: Option<String>,
}

impl UiTargetSnapshot {
    pub fn from_node(node: &UiNode) -> Option<Self> {
        let id = node.id.clone()?;
        let (disabled, value) = match &node.kind {
            UiNodeKind::Button { disabled, .. } => (*disabled, None),
            UiNodeKind::Select {
                disabled, value, ..
            }
            | UiNodeKind::TextInput {
                disabled, value, ..
            } => (*disabled, Some(value.clone())),
            _ => (node.semantics.disabled, None),
        };
        Some(Self {
            id,
            kind: node.kind.name().to_owned(),
            role: node.semantics.role,
            label: node.semantics.label.clone(),
            disabled,
            value,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum UiInteractionValidationError {
    UnsupportedVersion(u16),
    InvalidTarget(UiId),
    InvalidKeystroke,
    TextTooLarge { bytes: usize, maximum: usize },
}

impl std::fmt::Display for UiInteractionValidationError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnsupportedVersion(version) => {
                write!(formatter, "unsupported UI interaction version {version}")
            }
            Self::InvalidTarget(target) => {
                write!(formatter, "invalid stable UI target {}", target.as_str())
            }
            Self::InvalidKeystroke => write!(formatter, "invalid UI interaction keystroke"),
            Self::TextTooLarge { bytes, maximum } => write!(
                formatter,
                "UI interaction text is {bytes} bytes; maximum is {maximum}"
            ),
        }
    }
}

impl std::error::Error for UiInteractionValidationError {}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::UiNode;

    #[test]
    fn protocol_round_trip_keeps_stable_target_and_replace_policy() {
        let request = UiInteractionRequest::new(
            7,
            UiInteraction::Type {
                target: UiId::from("composer.input"),
                text: "Build it".into(),
                replace: true,
            },
        );
        let encoded = serde_json::to_string(&request).unwrap();
        let decoded: UiInteractionRequest = serde_json::from_str(&encoded).unwrap();

        assert_eq!(decoded, request);
        assert_eq!(decoded.validate(), Ok(()));
    }

    #[test]
    fn malformed_or_oversized_commands_fail_before_adapter_dispatch() {
        assert!(matches!(
            UiInteraction::Key {
                keystroke: "ctrl-j alt-1".into()
            }
            .validate(),
            Err(UiInteractionValidationError::InvalidKeystroke)
        ));
        assert!(matches!(
            UiInteraction::Type {
                target: UiId::from("input"),
                text: "x".repeat(MAX_UI_INTERACTION_TEXT_BYTES + 1),
                replace: true,
            }
            .validate(),
            Err(UiInteractionValidationError::TextTooLarge { .. })
        ));
    }

    #[test]
    fn target_snapshot_exposes_accessible_state_without_product_data() {
        let mut node = UiNode::text_input("search", "Search", "needle", "Find", "search.change");
        if let UiNodeKind::TextInput { disabled, .. } = &mut node.kind {
            *disabled = true;
        }
        let snapshot = UiTargetSnapshot::from_node(&node).unwrap();

        assert_eq!(snapshot.id, UiId::from("search"));
        assert_eq!(snapshot.role, UiRole::TextInput);
        assert_eq!(snapshot.label.as_deref(), Some("Search"));
        assert_eq!(snapshot.value.as_deref(), Some("needle"));
        assert!(snapshot.disabled);
    }
}
