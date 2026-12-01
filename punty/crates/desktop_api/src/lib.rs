//! GPUI-free typed transport for the Python Punty control plane.

pub mod auth;
pub mod client;
pub mod dto;
pub mod error;
pub mod mock;
pub mod service;
pub mod sse;

pub use auth::{BearerCredential, CredentialProvider, NoCredential, StaticCredentialProvider};
pub use client::ReqwestPuntyApi;
pub use dto::*;
pub use error::{ApiError, NormalizedProblem};
pub use mock::{MockCommand, MockFixture, MockPuntyApi};
pub use service::{ApprovalFilter, EventStream, EventStreamMessage, PuntyApi};
