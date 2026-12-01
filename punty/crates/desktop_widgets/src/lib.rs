//! Registered workbench widgets and configuration-page plugins.
//!
//! Each module renders from `DesktopReadModel` and emits typed `DesktopAction`
//! values. No widget owns a transport, filesystem, model, Git, or terminal
//! implementation and no concrete widget imports another concrete widget.

mod agents;
mod common;
mod composer;
mod config_notebook;
mod config_pages;
mod inference;
mod registry;
mod resource;
mod tasks;
mod terminal;
mod transcript;
mod usage;
mod workspace;

pub use registry::{register_config_pages, register_workbench_widgets};
