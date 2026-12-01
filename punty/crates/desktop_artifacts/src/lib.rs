//! Framework-neutral rich-message and artifact rendering contracts.
//!
//! This crate deliberately produces semantic render models rather than GPUI elements.
//! `desktop_widgets` can adapt those models into any component library without giving a
//! renderer access to HTTP, files, secrets, or application state.

mod artifact;
mod builtins;
mod message;
mod virtualization;

pub use artifact::*;
pub use builtins::*;
pub use message::*;
pub use virtualization::*;
