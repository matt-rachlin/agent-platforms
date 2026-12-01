//! Deterministic desktop fixture and screenshot-readiness contracts.
//!
//! Fixtures are presentation inputs, never an alternate control plane. Production state still
//! comes from the Python Punty projections.

mod fixtures;
mod readiness;
mod workflow;

pub use fixtures::*;
pub use readiness::*;
pub use workflow::*;
