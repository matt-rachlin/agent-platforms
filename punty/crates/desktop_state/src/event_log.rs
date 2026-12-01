use std::collections::{BTreeMap, HashSet};

use desktop_api::{EventEnvelope, EventId, RunId};
use thiserror::Error;

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct EventGap {
    pub expected_sequence: u64,
    pub received_sequence: u64,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum IngestOutcome {
    Applied,
    Duplicate,
    Stale,
    Gap(EventGap),
}

#[derive(Clone, Debug, Error, Eq, PartialEq)]
pub enum EventLogError {
    #[error("event {event_id} has no run ID")]
    MissingRun { event_id: EventId },
    #[error("event {event_id} belongs to {actual}, not selected run {expected}")]
    WrongRun {
        event_id: EventId,
        expected: RunId,
        actual: RunId,
    },
    #[error("event {event_id} has invalid sequence zero")]
    ZeroSequence { event_id: EventId },
    #[error("event {event_id} conflicts with event {existing_event_id} at sequence {sequence}")]
    SequenceConflict {
        event_id: EventId,
        existing_event_id: EventId,
        sequence: u64,
    },
}

#[derive(Clone, Debug)]
pub struct RunEventLog {
    run_id: RunId,
    cursor: u64,
    seen_ids: HashSet<EventId>,
    sequence_ids: BTreeMap<u64, EventId>,
    events: Vec<EventEnvelope>,
}

impl RunEventLog {
    pub fn new(run_id: RunId) -> Self {
        Self {
            run_id,
            cursor: 0,
            seen_ids: HashSet::new(),
            sequence_ids: BTreeMap::new(),
            events: Vec::new(),
        }
    }

    pub fn run_id(&self) -> &RunId {
        &self.run_id
    }

    pub fn cursor(&self) -> u64 {
        self.cursor
    }

    pub fn events(&self) -> &[EventEnvelope] {
        &self.events
    }

    pub fn ingest(&mut self, event: EventEnvelope) -> Result<IngestOutcome, EventLogError> {
        let actual = event
            .run_id
            .clone()
            .ok_or_else(|| EventLogError::MissingRun {
                event_id: event.event_id.clone(),
            })?;
        if actual != self.run_id {
            return Err(EventLogError::WrongRun {
                event_id: event.event_id,
                expected: self.run_id.clone(),
                actual,
            });
        }
        if event.sequence == 0 {
            return Err(EventLogError::ZeroSequence {
                event_id: event.event_id,
            });
        }
        if self.seen_ids.contains(&event.event_id) {
            return Ok(IngestOutcome::Duplicate);
        }
        if event.sequence <= self.cursor {
            if let Some(existing_event_id) = self.sequence_ids.get(&event.sequence) {
                return Err(EventLogError::SequenceConflict {
                    event_id: event.event_id,
                    existing_event_id: existing_event_id.clone(),
                    sequence: event.sequence,
                });
            }
            return Ok(IngestOutcome::Stale);
        }
        let expected = self.cursor + 1;
        if event.sequence != expected {
            return Ok(IngestOutcome::Gap(EventGap {
                expected_sequence: expected,
                received_sequence: event.sequence,
            }));
        }
        self.cursor = event.sequence;
        self.seen_ids.insert(event.event_id.clone());
        self.sequence_ids
            .insert(event.sequence, event.event_id.clone());
        self.events.push(event);
        Ok(IngestOutcome::Applied)
    }
}
