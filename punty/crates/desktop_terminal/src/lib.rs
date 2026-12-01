//! Framework-neutral runtime-log and future PTY contracts.
//!
//! Clearing, pausing, filtering, and searching affect only this local projection. The Python
//! Punty remains authoritative for executions and canonical logs.

mod contracts;
mod model;

pub use contracts::*;
pub use model::*;
