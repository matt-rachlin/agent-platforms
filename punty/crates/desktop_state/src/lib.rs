//! Framework-neutral desktop actions, immutable read models, canonical-event reducers, and
//! synchronization helpers. This crate has no GPUI, HTTP implementation, filesystem, or Git
//! dependency.

pub mod action;
pub mod event_log;
pub mod model;
pub mod store;
pub mod sync;

pub use action::{
    ActionDispatcher, ActionId, ConfigPageId, DesktopAction, DispatchError,
    FileTransferDestination, FileUploadRequest, OperationIdentity, OperationKind,
};
pub use desktop_api::{
    AgentDefinitionId, AgentInstanceId, ApprovalId, ArtifactId, EventId, GitBranch, GitStatusEntry,
    GitStatusKind, KnowledgeBaseId, RunId, ScheduleId, TaskId, TeamInstanceId, WorkspaceGitDiff,
    WorkspaceGitDiffQuery, WorkspaceGitStatus, WorkspaceId,
};
pub use event_log::{EventGap as StoreEventGap, EventLogError, IngestOutcome, RunEventLog};
pub use model::{
    ConnectionState, DesktopReadModel, DispatchFailure, InferencePreferences, LocalPreferences,
    OpenResource, PendingAction, PendingState, ResourceClass, ResourceContent, ResourceState,
    TopologyEdge, TopologyEdgeKind, TopologySnapshot, TranscriptEntry, TranscriptKind,
    TransferKind, TransferRecord,
};
pub use store::{ApplyOutcome, DesktopStore, StateUpdate, StoreError};
pub use sync::{
    EventGap as SyncEventGap, ReconnectPolicy, SnapshotBatch, SnapshotPager, StreamReport,
    SyncError, consume_stream_once,
};
