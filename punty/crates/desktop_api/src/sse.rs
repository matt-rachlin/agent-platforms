//! Incremental Server-Sent Events parsing.
//!
//! The parser is transport-agnostic and accepts arbitrarily fragmented byte chunks. It keeps
//! comments so the state layer can distinguish a live idle stream from a silent connection.

use std::mem;

use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::dto::EventEnvelope;

pub const DEFAULT_MAX_EVENT_BYTES: usize = 2 * 1024 * 1024;

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct SseFrame {
    pub id: Option<String>,
    pub event: Option<String>,
    pub data: String,
    pub retry_millis: Option<u64>,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum SseItem {
    Event(SseFrame),
    Comment(String),
}

#[derive(Debug, Error)]
pub enum SseDecodeError {
    #[error("SSE line or event exceeded the {limit} byte safety limit")]
    TooLarge { limit: usize },
    #[error("SSE contained non-UTF-8 text")]
    InvalidUtf8,
    #[error("SSE event contained invalid JSON: {0}")]
    InvalidJson(String),
    #[error("SSE frame ID {frame_id:?} did not match payload event ID {payload_id:?}")]
    EventIdMismatch {
        frame_id: String,
        payload_id: String,
    },
}

#[derive(Default)]
struct PendingEvent {
    id: Option<String>,
    event: Option<String>,
    data: Vec<String>,
    retry_millis: Option<u64>,
    bytes: usize,
}

impl PendingEvent {
    fn is_empty(&self) -> bool {
        self.id.is_none()
            && self.event.is_none()
            && self.data.is_empty()
            && self.retry_millis.is_none()
    }

    fn into_frame(self) -> Option<SseFrame> {
        if self.data.is_empty() {
            return None;
        }
        Some(SseFrame {
            id: self.id,
            event: self.event,
            data: self.data.join("\n"),
            retry_millis: self.retry_millis,
        })
    }
}

pub struct SseDecoder {
    line: Vec<u8>,
    pending: PendingEvent,
    max_event_bytes: usize,
    skip_lf_after_cr: bool,
}

impl Default for SseDecoder {
    fn default() -> Self {
        Self::new(DEFAULT_MAX_EVENT_BYTES)
    }
}

impl SseDecoder {
    pub fn new(max_event_bytes: usize) -> Self {
        Self {
            line: Vec::new(),
            pending: PendingEvent::default(),
            max_event_bytes,
            skip_lf_after_cr: false,
        }
    }

    pub fn feed(&mut self, chunk: &[u8]) -> Result<Vec<SseItem>, SseDecodeError> {
        let mut output = Vec::new();
        for &byte in chunk {
            if self.skip_lf_after_cr {
                self.skip_lf_after_cr = false;
                if byte == b'\n' {
                    continue;
                }
            }
            match byte {
                b'\n' => self.finish_line(&mut output)?,
                b'\r' => {
                    self.finish_line(&mut output)?;
                    self.skip_lf_after_cr = true;
                }
                value => {
                    self.line.push(value);
                    if self.line.len() > self.max_event_bytes {
                        return Err(SseDecodeError::TooLarge {
                            limit: self.max_event_bytes,
                        });
                    }
                }
            }
        }
        Ok(output)
    }

    pub fn finish(&mut self) -> Result<Vec<SseItem>, SseDecodeError> {
        // SSE dispatch is delimited by an empty line. EOF is not a substitute for that delimiter:
        // accepting a pending frame here could advance the durable sequence cursor with bytes from
        // a response that was truncated in transit. Complete frames were already returned by
        // `feed`; discard everything that remains and recover it through snapshot + cursor resume.
        self.line.clear();
        self.pending = PendingEvent::default();
        self.skip_lf_after_cr = false;
        Ok(Vec::new())
    }

    fn finish_line(&mut self, output: &mut Vec<SseItem>) -> Result<(), SseDecodeError> {
        let bytes = mem::take(&mut self.line);
        let line = String::from_utf8(bytes).map_err(|_| SseDecodeError::InvalidUtf8)?;
        if line.is_empty() {
            self.dispatch(output);
            return Ok(());
        }
        if let Some(comment) = line.strip_prefix(':') {
            output.push(SseItem::Comment(
                comment.strip_prefix(' ').unwrap_or(comment).to_owned(),
            ));
            return Ok(());
        }
        // Comments are independent heartbeat records, not fields in the pending event. Keeping
        // them out of this budget prevents a healthy, long-lived idle connection from eventually
        // failing only because it received many heartbeats.
        self.pending.bytes = self.pending.bytes.saturating_add(line.len());
        if self.pending.bytes > self.max_event_bytes {
            return Err(SseDecodeError::TooLarge {
                limit: self.max_event_bytes,
            });
        }
        let (field, value) = line
            .split_once(':')
            .map_or((line.as_str(), ""), |(field, value)| {
                (field, value.strip_prefix(' ').unwrap_or(value))
            });
        match field {
            "data" => self.pending.data.push(value.to_owned()),
            "event" => self.pending.event = Some(value.to_owned()),
            "id" if !value.contains('\0') => self.pending.id = Some(value.to_owned()),
            "retry" if value.bytes().all(|byte| byte.is_ascii_digit()) => {
                self.pending.retry_millis = value.parse().ok();
            }
            _ => {}
        }
        Ok(())
    }

    fn dispatch(&mut self, output: &mut Vec<SseItem>) {
        if self.pending.is_empty() {
            return;
        }
        if let Some(frame) = mem::take(&mut self.pending).into_frame() {
            output.push(SseItem::Event(frame));
        }
    }
}

pub fn decode_canonical_event(frame: SseFrame) -> Result<EventEnvelope, SseDecodeError> {
    let envelope: EventEnvelope = serde_json::from_str(&frame.data)
        .map_err(|error| SseDecodeError::InvalidJson(error.to_string()))?;
    if let Some(frame_id) = frame.id
        && frame_id != envelope.event_id.as_str()
    {
        return Err(SseDecodeError::EventIdMismatch {
            frame_id,
            payload_id: envelope.event_id.to_string(),
        });
    }
    Ok(envelope)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fragmented_crlf_multiline_and_heartbeat_are_preserved() {
        let mut decoder = SseDecoder::default();
        let mut items = Vec::new();
        for chunk in [
            &b": heart"[..],
            &b"beat\r"[..],
            &b"\nid: evt_1\r\ndata: {\"a\":"[..],
            &b"1}\r\ndata: tail\r\nretry: 250\r\n\r\n"[..],
        ] {
            items.extend(decoder.feed(chunk).expect("valid SSE"));
        }
        assert_eq!(items[0], SseItem::Comment("heartbeat".to_owned()));
        assert_eq!(
            items[1],
            SseItem::Event(SseFrame {
                id: Some("evt_1".to_owned()),
                event: None,
                data: "{\"a\":1}\ntail".to_owned(),
                retry_millis: Some(250),
            })
        );
    }

    #[test]
    fn oversized_input_fails_closed() {
        let mut decoder = SseDecoder::new(4);
        assert!(matches!(
            decoder.feed(b"data: too much"),
            Err(SseDecodeError::TooLarge { limit: 4 })
        ));
    }

    #[test]
    fn heartbeat_comments_do_not_accumulate_in_the_event_budget() {
        let mut decoder = SseDecoder::new(16);
        for _ in 0..10_000 {
            assert_eq!(
                decoder.feed(b": heartbeat\n").expect("bounded heartbeat"),
                vec![SseItem::Comment("heartbeat".to_owned())]
            );
        }
        assert!(decoder.finish().expect("empty event buffer").is_empty());
    }

    #[test]
    fn eof_discards_an_unterminated_event() {
        let mut decoder = SseDecoder::default();
        assert!(
            decoder
                .feed(b"id: evt_truncated\ndata: {\"sequence\":1}\n")
                .expect("well-formed partial bytes")
                .is_empty()
        );
        assert!(decoder.finish().expect("EOF cleanup").is_empty());

        assert_eq!(
            decoder
                .feed(b"id: evt_complete\ndata: {}\n\n")
                .expect("complete frame")
                .len(),
            1
        );
    }
}
