use std::collections::HashSet;
use std::time::Duration;

use desktop_api::{ApiError, EventEnvelope, EventId, EventStreamMessage, PuntyApi, RunId};
use futures::StreamExt;
use thiserror::Error;

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct EventGap {
    pub expected_sequence: u64,
    pub received_sequence: u64,
}

#[derive(Clone, Debug, Error, PartialEq)]
pub enum SyncError {
    #[error(transparent)]
    Api(#[from] ApiError),
    #[error("event sequence gap: expected {0:?}")]
    Gap(EventGap),
    #[error("event {event_id} did not belong to run {run_id}")]
    WrongRun { event_id: EventId, run_id: RunId },
    #[error("received a new event ID at stale sequence {sequence}")]
    ConflictingStaleSequence { sequence: u64 },
    #[error("snapshot pagination made no cursor progress")]
    NoSnapshotProgress,
    #[error("snapshot pagination exceeded {max_pages} pages")]
    SnapshotPageLimit { max_pages: usize },
}

#[derive(Clone, Debug, PartialEq)]
pub struct SnapshotBatch {
    pub events: Vec<EventEnvelope>,
    pub pages: usize,
    pub last_sequence: u64,
}

#[derive(Clone, Debug)]
pub struct SnapshotPager {
    pub max_pages: usize,
}

impl Default for SnapshotPager {
    fn default() -> Self {
        Self { max_pages: 10_000 }
    }
}

impl SnapshotPager {
    /// Pages until the backend returns an empty page. It intentionally does not depend on the
    /// server's current hard-coded page size.
    pub async fn load_missing(
        &self,
        api: &(dyn PuntyApi + Send + Sync),
        run_id: &RunId,
        after_sequence: u64,
    ) -> Result<SnapshotBatch, SyncError> {
        let mut cursor = after_sequence;
        let mut pages = 0;
        let mut events = Vec::new();
        let mut seen_ids = HashSet::new();
        loop {
            if pages >= self.max_pages {
                return Err(SyncError::SnapshotPageLimit {
                    max_pages: self.max_pages,
                });
            }
            let page = api.event_snapshot(run_id, cursor).await?;
            pages += 1;
            if page.is_empty() {
                break;
            }
            let before = cursor;
            for event in page {
                validate_run(run_id, &event)?;
                if !seen_ids.insert(event.event_id.clone()) {
                    continue;
                }
                if event.sequence <= cursor {
                    return Err(SyncError::ConflictingStaleSequence {
                        sequence: event.sequence,
                    });
                }
                let expected = cursor + 1;
                if event.sequence != expected {
                    return Err(SyncError::Gap(EventGap {
                        expected_sequence: expected,
                        received_sequence: event.sequence,
                    }));
                }
                cursor = event.sequence;
                events.push(event);
            }
            if cursor == before {
                return Err(SyncError::NoSnapshotProgress);
            }
        }
        Ok(SnapshotBatch {
            events,
            pages,
            last_sequence: cursor,
        })
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct StreamReport {
    pub events: usize,
    pub duplicates: usize,
    pub heartbeats: usize,
    pub last_sequence: u64,
}

/// Consumes one connection until EOF/error. The application owns task spawning and calls this
/// again according to `ReconnectPolicy`; this module owns neither Tokio nor a GUI runtime.
pub async fn consume_stream_once(
    api: &(dyn PuntyApi + Send + Sync),
    run_id: &RunId,
    after_sequence: u64,
    mut accept: impl FnMut(EventStreamMessage) -> Result<(), SyncError>,
) -> Result<StreamReport, SyncError> {
    let mut stream = api.event_stream(run_id, after_sequence, &[]).await?;
    let mut cursor = after_sequence;
    let mut seen = HashSet::new();
    let mut report = StreamReport {
        events: 0,
        duplicates: 0,
        heartbeats: 0,
        last_sequence: cursor,
    };
    while let Some(message) = stream.next().await {
        let message = message?;
        match &message {
            EventStreamMessage::Heartbeat { .. } => {
                report.heartbeats += 1;
                accept(message)?;
            }
            EventStreamMessage::Event(event) => {
                validate_run(run_id, event)?;
                if !seen.insert(event.event_id.clone()) {
                    report.duplicates += 1;
                    continue;
                }
                if event.sequence <= cursor {
                    // A reconnecting server may replay the cursor event; it is safe only when its
                    // ID was already observed during this connection. A new ID at an old sequence
                    // is conflicting evidence and must trigger snapshot recovery.
                    return Err(SyncError::ConflictingStaleSequence {
                        sequence: event.sequence,
                    });
                }
                let expected = cursor + 1;
                if event.sequence != expected {
                    return Err(SyncError::Gap(EventGap {
                        expected_sequence: expected,
                        received_sequence: event.sequence,
                    }));
                }
                cursor = event.sequence;
                report.events += 1;
                report.last_sequence = cursor;
                accept(message)?;
            }
        }
    }
    Ok(report)
}

fn validate_run(run_id: &RunId, event: &EventEnvelope) -> Result<(), SyncError> {
    if event.run_id.as_ref() != Some(run_id) {
        return Err(SyncError::WrongRun {
            event_id: event.event_id.clone(),
            run_id: run_id.clone(),
        });
    }
    Ok(())
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ReconnectPolicy {
    pub initial_delay: Duration,
    pub max_delay: Duration,
    pub multiplier: u32,
    pub max_attempts: Option<u32>,
}

impl Default for ReconnectPolicy {
    fn default() -> Self {
        Self {
            initial_delay: Duration::from_millis(250),
            max_delay: Duration::from_secs(30),
            multiplier: 2,
            max_attempts: None,
        }
    }
}

impl ReconnectPolicy {
    pub fn delay_for(&self, attempt: u32) -> Option<Duration> {
        if self.max_attempts.is_some_and(|limit| attempt >= limit) {
            return None;
        }
        let factor = (self.multiplier.max(1) as u128).saturating_pow(attempt);
        let millis = self.initial_delay.as_millis().saturating_mul(factor);
        Some(Duration::from_millis(
            millis.min(self.max_delay.as_millis()) as u64,
        ))
    }
}
