use serde::{Deserialize, Serialize};

use crate::{UiActionId, UiId};

/// Framework-neutral events emitted by an adapter after operator interaction.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum UiEvent {
    Activated {
        source: UiId,
        action: UiActionId,
    },
    ValueChanged {
        source: UiId,
        action: UiActionId,
        value: String,
    },
    Submitted {
        source: UiId,
        action: UiActionId,
        value: String,
    },
    SelectionChanged {
        source: UiId,
        action: UiActionId,
        value: String,
    },
    FocusChanged {
        source: UiId,
        focused: bool,
    },
}

/// Effect boundary used by framework adapters. Implementations normally bridge
/// stable action IDs into the desktop action dispatcher.
pub trait UiEventSink: Send + Sync + 'static {
    fn emit(&self, event: UiEvent);
}

impl<F> UiEventSink for F
where
    F: Fn(UiEvent) + Send + Sync + 'static,
{
    fn emit(&self, event: UiEvent) {
        self(event);
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct NoopUiEventSink;

impl UiEventSink for NoopUiEventSink {
    fn emit(&self, _event: UiEvent) {}
}
