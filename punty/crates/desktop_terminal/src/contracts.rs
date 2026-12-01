use std::collections::{BTreeMap, BTreeSet};

use async_trait::async_trait;
use futures::stream::BoxStream;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LogStreamKind {
    Runtime,
    Tool,
    Event,
    Stdout,
    Stderr,
    Model,
    Sandbox,
    Unknown(String),
}

impl LogStreamKind {
    pub fn label(&self) -> &str {
        match self {
            Self::Runtime => "runtime",
            Self::Tool => "tool",
            Self::Event => "event",
            Self::Stdout => "stdout",
            Self::Stderr => "stderr",
            Self::Model => "model",
            Self::Sandbox => "sandbox",
            Self::Unknown(value) => value,
        }
    }
}

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LogLevel {
    Trace,
    Debug,
    Info,
    Warn,
    Error,
    Unknown(String),
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct LogRecord {
    pub id: String,
    pub sequence: u64,
    pub occurred_at: String,
    pub stream: LogStreamKind,
    pub level: LogLevel,
    pub agent_id: Option<String>,
    pub job_id: Option<String>,
    pub text: String,
    #[serde(default)]
    pub fields: BTreeMap<String, Value>,
}

#[derive(Clone, Debug, Default, Eq, PartialEq, Serialize, Deserialize)]
pub struct LogFilter {
    #[serde(default)]
    pub streams: BTreeSet<LogStreamKind>,
    #[serde(default)]
    pub levels: BTreeSet<LogLevel>,
    pub agent_id: Option<String>,
    pub job_id: Option<String>,
    pub query: String,
}

impl LogFilter {
    pub fn matches(&self, record: &LogRecord) -> bool {
        if !self.streams.is_empty() && !self.streams.contains(&record.stream) {
            return false;
        }
        if !self.levels.is_empty() && !self.levels.contains(&record.level) {
            return false;
        }
        if self
            .agent_id
            .as_ref()
            .is_some_and(|agent| record.agent_id.as_ref() != Some(agent))
        {
            return false;
        }
        if self
            .job_id
            .as_ref()
            .is_some_and(|job| record.job_id.as_ref() != Some(job))
        {
            return false;
        }
        let query = self.query.trim();
        query.is_empty() || record.text.to_lowercase().contains(&query.to_lowercase())
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct LogSnapshotRequest {
    pub run_id: String,
    pub after_sequence: u64,
    pub limit: usize,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct LogSubscriptionRequest {
    pub run_id: String,
    pub after_sequence: u64,
}

#[derive(Debug, Error, Clone, Eq, PartialEq)]
pub enum LogStreamError {
    #[error("runtime log capability is unavailable")]
    Unavailable,
    #[error("runtime log authorization was denied")]
    PermissionDenied,
    #[error("runtime log cursor is stale and must be resynchronized")]
    StaleCursor,
    #[error("runtime log transport failed: {0}")]
    Transport(String),
    #[error("runtime log payload was malformed: {0}")]
    Malformed(String),
}

pub type LogRecordStream = BoxStream<'static, Result<LogRecord, LogStreamError>>;

#[async_trait]
pub trait RuntimeLogService: Send + Sync {
    async fn snapshot(&self, request: LogSnapshotRequest)
    -> Result<Vec<LogRecord>, LogStreamError>;

    async fn subscribe(
        &self,
        request: LogSubscriptionRequest,
    ) -> Result<LogRecordStream, LogStreamError>;
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TerminalSurfaceMode {
    LogStream,
    Pty,
}

#[derive(Debug, Error, Clone, Eq, PartialEq)]
pub enum PtyError {
    #[error("interactive PTY capability is not exposed by the backend")]
    Unsupported,
    #[error("interactive PTY authorization was denied")]
    PermissionDenied,
    #[error("interactive PTY transport failed: {0}")]
    Transport(String),
}

#[async_trait]
pub trait PtySurfaceService: Send + Sync {
    async fn open(&self, run_id: &str, execution_id: Option<&str>) -> Result<String, PtyError>;
    async fn input(&self, session_id: &str, bytes: &[u8]) -> Result<(), PtyError>;
    async fn resize(&self, session_id: &str, columns: u16, rows: u16) -> Result<(), PtyError>;
    async fn close(&self, session_id: &str) -> Result<(), PtyError>;
}
