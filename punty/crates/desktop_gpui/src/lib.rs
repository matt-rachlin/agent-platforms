//! The sole GPUI adaptation boundary for the Punty desktop.
//!
//! Product widgets emit framework-neutral [`desktop_components::UiNode`] trees.
//! This crate owns native application/window startup, GPUI rendering, keyboard
//! focus, text input, and conversion back to stable UI events. No GPUI type is
//! exposed by the public API.

mod application;
#[cfg(unix)]
mod automation;
mod interpreter;
mod text_input;

pub use application::{AdapterError, DesktopWindowAdapter, WindowOrigin, WindowSpec};
#[cfg(unix)]
pub use automation::UI_AUTOMATION_SOCKET_ENV;

/// Exact upstream revision validated by the Fedora/Wayland spike and pinned by
/// the workspace dependency table.
pub const GPUI_REVISION: &str = "4bd1993783703e92affb781503916d1f152f599f";
