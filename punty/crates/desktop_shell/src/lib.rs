//! Framework-neutral layout shell and plugin registries.
//!
//! This crate has no knowledge of GPUI or concrete workbench widgets. Layout
//! nodes resolve through registries and render into `desktop_components::UiNode`.

mod config;
mod layout;
mod registry;
mod shell;

pub use config::*;
pub use layout::*;
pub use registry::*;
pub use shell::*;
