//! Framework-neutral UI render tree and reusable component constructors.
//!
//! Widgets produce [`UiNode`] trees and receive [`UiEvent`] values. The GPUI
//! adapter interprets the tree; no GPUI type crosses this crate boundary.

mod event;
mod gallery;
mod interaction;
mod live;
mod tree;

pub use event::{NoopUiEventSink, UiEvent, UiEventSink};
pub use gallery::component_gallery_fixture;
pub use interaction::{
    MAX_UI_INTERACTION_TEXT_BYTES, UI_INTERACTION_PROTOCOL_VERSION, UiInteraction,
    UiInteractionRequest, UiInteractionResponse, UiInteractionValidationError, UiTargetSnapshot,
};
pub use live::{
    NoopUiFrameObserver, UiFrameObserver, UiFramePresented, UiTreeListener, UiTreeSnapshot,
    UiTreeSource, UiTreeSubscription, UiWindowState,
};
pub use tree::{
    BadgeTone, ButtonVariant, CrossAxisAlignment, MainAxisAlignment, ScrollAxis, ScrollFollowMode,
    SelectOption, UiActionId, UiBorder, UiFlexBasis, UiId, UiInsets, UiLength, UiNode, UiNodeKind,
    UiRole, UiSemantics, UiStyle, UiTreeValidationError,
};
