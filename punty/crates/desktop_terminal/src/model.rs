use std::collections::{HashSet, VecDeque};

use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::{LogFilter, LogRecord};

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct TerminalLimits {
    pub max_records: usize,
    pub max_total_bytes: usize,
    pub max_record_bytes: usize,
    pub max_copy_bytes: usize,
    pub max_search_query_bytes: usize,
    pub max_window_records: usize,
}

impl Default for TerminalLimits {
    fn default() -> Self {
        Self {
            max_records: 50_000,
            max_total_bytes: 16 * 1024 * 1024,
            max_record_bytes: 256 * 1024,
            max_copy_bytes: 1024 * 1024,
            max_search_query_bytes: 512,
            max_window_records: 2_000,
        }
    }
}

impl TerminalLimits {
    pub fn validate(self) -> Result<Self, TerminalModelError> {
        if self.max_records == 0
            || self.max_total_bytes == 0
            || self.max_record_bytes < 256
            || self.max_copy_bytes == 0
            || self.max_search_query_bytes == 0
            || self.max_window_records == 0
        {
            return Err(TerminalModelError::InvalidLimits);
        }
        if self.max_record_bytes > self.max_total_bytes {
            return Err(TerminalModelError::InvalidLimits);
        }
        Ok(self)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum SearchDirection {
    Forward,
    Backward,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct SearchHit {
    pub visible_index: usize,
    pub record_id: String,
    pub byte_start: usize,
    pub byte_end: usize,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct CopyBuffer {
    pub text: String,
    pub record_count: usize,
    pub truncated: bool,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum IngestOutcome {
    Duplicate,
    Accepted {
        record_clipped: bool,
        records_evicted: usize,
        non_monotonic_sequence: bool,
    },
}

#[derive(Debug, Error, Clone, Eq, PartialEq)]
pub enum TerminalModelError {
    #[error("terminal limits must be positive and internally consistent")]
    InvalidLimits,
    #[error("search query exceeds the configured byte limit")]
    SearchQueryTooLong,
    #[error("copy range is invalid")]
    InvalidCopyRange,
}

#[derive(Clone, Debug)]
struct StoredRecord {
    arrival: u64,
    bytes: usize,
    record: LogRecord,
}

/// Bounded local projection for the runtime terminal.
///
/// Pausing freezes the local viewport at an arrival watermark but never stops ingestion or asks
/// the backend to discard events. Clearing deletes only this local projection.
#[derive(Clone, Debug)]
pub struct LogStreamModel {
    limits: TerminalLimits,
    records: VecDeque<StoredRecord>,
    seen_ids: HashSet<String>,
    total_bytes: usize,
    next_arrival: u64,
    last_sequence: Option<u64>,
    filter: LogFilter,
    following: bool,
    paused_at_arrival: Option<u64>,
    unseen_count: usize,
}

impl LogStreamModel {
    pub fn new(limits: TerminalLimits) -> Result<Self, TerminalModelError> {
        Ok(Self {
            limits: limits.validate()?,
            records: VecDeque::new(),
            seen_ids: HashSet::new(),
            total_bytes: 0,
            next_arrival: 1,
            last_sequence: None,
            filter: LogFilter::default(),
            following: true,
            paused_at_arrival: None,
            unseen_count: 0,
        })
    }

    pub fn with_default_limits() -> Self {
        Self::new(TerminalLimits::default()).expect("default terminal limits are valid")
    }

    pub fn limits(&self) -> TerminalLimits {
        self.limits
    }

    pub fn len(&self) -> usize {
        self.records.len()
    }

    pub fn is_empty(&self) -> bool {
        self.records.is_empty()
    }

    pub fn total_bytes(&self) -> usize {
        self.total_bytes
    }

    pub fn last_sequence(&self) -> Option<u64> {
        self.last_sequence
    }

    pub fn filter(&self) -> &LogFilter {
        &self.filter
    }

    pub fn set_filter(&mut self, mut filter: LogFilter) {
        filter.query = truncate_utf8(&filter.query, self.limits.max_search_query_bytes).0;
        self.filter = filter;
    }

    pub fn is_following(&self) -> bool {
        self.following
    }

    pub fn set_following(&mut self, following: bool) {
        self.following = following;
        if following && self.paused_at_arrival.is_none() {
            self.unseen_count = 0;
        }
    }

    pub fn is_paused(&self) -> bool {
        self.paused_at_arrival.is_some()
    }

    pub fn pause(&mut self) {
        self.paused_at_arrival = Some(self.next_arrival.saturating_sub(1));
    }

    pub fn resume(&mut self) {
        self.paused_at_arrival = None;
        if self.following {
            self.unseen_count = 0;
        }
    }

    pub fn jump_to_latest(&mut self) {
        self.following = true;
        self.paused_at_arrival = None;
        self.unseen_count = 0;
    }

    pub fn unseen_count(&self) -> usize {
        self.unseen_count
    }

    pub fn ingest(&mut self, mut record: LogRecord) -> IngestOutcome {
        let record_clipped = bound_record(&mut record, self.limits.max_record_bytes);
        if self.seen_ids.contains(&record.id) {
            return IngestOutcome::Duplicate;
        }
        let non_monotonic_sequence = self
            .last_sequence
            .is_some_and(|last| record.sequence <= last);
        self.last_sequence = Some(
            self.last_sequence
                .map_or(record.sequence, |last| last.max(record.sequence)),
        );

        let bytes = record_size(&record).min(self.limits.max_record_bytes);

        let arrival = self.next_arrival;
        self.next_arrival = self.next_arrival.saturating_add(1);
        self.total_bytes = self.total_bytes.saturating_add(bytes);
        self.seen_ids.insert(record.id.clone());
        self.records.push_back(StoredRecord {
            arrival,
            bytes,
            record,
        });

        let mut records_evicted = 0;
        while self.records.len() > self.limits.max_records
            || self.total_bytes > self.limits.max_total_bytes
        {
            let Some(oldest) = self.records.pop_front() else {
                break;
            };
            self.total_bytes = self.total_bytes.saturating_sub(oldest.bytes);
            self.seen_ids.remove(&oldest.record.id);
            records_evicted += 1;
        }

        if self.paused_at_arrival.is_some() || !self.following {
            self.unseen_count = self.unseen_count.saturating_add(1);
        }

        IngestOutcome::Accepted {
            record_clipped,
            records_evicted,
            non_monotonic_sequence,
        }
    }

    pub fn filtered_count(&self) -> usize {
        self.filtered_records().count()
    }

    pub fn visible_window(&self, start: usize, requested: usize) -> Vec<&LogRecord> {
        let take = requested.min(self.limits.max_window_records);
        self.filtered_records()
            .skip(start)
            .take(take)
            .map(|stored| &stored.record)
            .collect()
    }

    pub fn search(
        &self,
        query: &str,
        from_visible_index: Option<usize>,
        direction: SearchDirection,
    ) -> Result<Option<SearchHit>, TerminalModelError> {
        if query.len() > self.limits.max_search_query_bytes {
            return Err(TerminalModelError::SearchQueryTooLong);
        }
        if query.is_empty() {
            return Ok(None);
        }
        let visible: Vec<&StoredRecord> = self.filtered_records().collect();
        if visible.is_empty() {
            return Ok(None);
        }
        let query_lower = query.to_lowercase();
        let indices: Box<dyn Iterator<Item = usize>> = match direction {
            SearchDirection::Forward => {
                let start = from_visible_index.map_or(0, |index| index.saturating_add(1));
                Box::new((start..visible.len()).chain(0..start.min(visible.len())))
            }
            SearchDirection::Backward => {
                let start = from_visible_index
                    .unwrap_or(visible.len())
                    .min(visible.len());
                Box::new((0..start).rev().chain((start..visible.len()).rev()))
            }
        };
        for index in indices {
            let text_lower = visible[index].record.text.to_lowercase();
            if let Some(byte_start) = text_lower.find(&query_lower) {
                return Ok(Some(SearchHit {
                    visible_index: index,
                    record_id: visible[index].record.id.clone(),
                    byte_start,
                    byte_end: byte_start + query_lower.len(),
                }));
            }
        }
        Ok(None)
    }

    pub fn copy_visible_range(
        &self,
        start: usize,
        end_exclusive: usize,
    ) -> Result<CopyBuffer, TerminalModelError> {
        if start > end_exclusive {
            return Err(TerminalModelError::InvalidCopyRange);
        }
        let mut text = String::new();
        let mut record_count = 0;
        let mut truncated = false;
        for stored in self
            .filtered_records()
            .skip(start)
            .take(end_exclusive.saturating_sub(start))
        {
            let line = format!(
                "{} [{}] {}\n",
                stored.record.occurred_at,
                stored.record.stream.label(),
                stored.record.text
            );
            let remaining = self.limits.max_copy_bytes.saturating_sub(text.len());
            if line.len() > remaining {
                text.push_str(&truncate_utf8(&line, remaining).0);
                if remaining > 0 {
                    record_count += 1;
                }
                truncated = true;
                break;
            }
            text.push_str(&line);
            record_count += 1;
        }
        Ok(CopyBuffer {
            text,
            record_count,
            truncated,
        })
    }

    /// Clears only the local viewport cache. It never calls or mutates the backend.
    pub fn clear_local_view(&mut self) {
        self.records.clear();
        self.seen_ids.clear();
        self.total_bytes = 0;
        self.paused_at_arrival = None;
        self.unseen_count = 0;
    }

    fn filtered_records(&self) -> impl Iterator<Item = &StoredRecord> {
        let pause_watermark = self.paused_at_arrival;
        self.records.iter().filter(move |stored| {
            pause_watermark.is_none_or(|watermark| stored.arrival <= watermark)
                && self.filter.matches(&stored.record)
        })
    }
}

fn record_size(record: &LogRecord) -> usize {
    record.id.len()
        + record.occurred_at.len()
        + record.agent_id.as_ref().map_or(0, String::len)
        + record.job_id.as_ref().map_or(0, String::len)
        + record.text.len()
        + serde_json::to_vec(&record.fields).map_or(0, |bytes| bytes.len())
        + 64
}

fn bound_record(record: &mut LogRecord, max_bytes: usize) -> bool {
    let mut clipped = false;
    let identifier_budget = (max_bytes / 8).clamp(16, 512);
    let timestamp_budget = (max_bytes / 8).clamp(16, 128);

    let (id, id_clipped) = truncate_utf8(&record.id, identifier_budget);
    record.id = id;
    clipped |= id_clipped;
    let (occurred_at, occurred_clipped) = truncate_utf8(&record.occurred_at, timestamp_budget);
    record.occurred_at = occurred_at;
    clipped |= occurred_clipped;
    if let Some(agent_id) = record.agent_id.as_mut() {
        let (bounded, was_clipped) = truncate_utf8(agent_id, identifier_budget);
        *agent_id = bounded;
        clipped |= was_clipped;
    }
    if let Some(job_id) = record.job_id.as_mut() {
        let (bounded, was_clipped) = truncate_utf8(job_id, identifier_budget);
        *job_id = bounded;
        clipped |= was_clipped;
    }

    let fields_budget = max_bytes / 4;
    if serde_json::to_vec(&record.fields).map_or(usize::MAX, |value| value.len()) > fields_budget {
        record.fields.clear();
        record
            .fields
            .insert("_truncated".to_string(), serde_json::Value::Bool(true));
        clipped = true;
    }

    let fixed_bytes = record_size(record).saturating_sub(record.text.len());
    let text_budget = max_bytes.saturating_sub(fixed_bytes);
    let (text, text_clipped) = truncate_utf8(&record.text, text_budget);
    record.text = text;
    clipped | text_clipped
}

fn truncate_utf8(value: &str, max_bytes: usize) -> (String, bool) {
    if value.len() <= max_bytes {
        return (value.to_string(), false);
    }
    if max_bytes == 0 {
        return (String::new(), true);
    }
    const MARKER: &str = "\n…[truncated]";
    let content_budget = max_bytes.saturating_sub(MARKER.len());
    let mut end = content_budget.min(value.len());
    while end > 0 && !value.is_char_boundary(end) {
        end -= 1;
    }
    let mut result = value[..end].to_string();
    if MARKER.len() <= max_bytes.saturating_sub(result.len()) {
        result.push_str(MARKER);
    }
    (result, true)
}
