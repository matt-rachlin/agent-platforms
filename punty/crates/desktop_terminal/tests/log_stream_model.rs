use std::collections::{BTreeMap, BTreeSet};

use desktop_terminal::{
    IngestOutcome, LogFilter, LogLevel, LogRecord, LogStreamKind, LogStreamModel, SearchDirection,
    TerminalLimits, TerminalModelError,
};
use serde_json::json;

fn limits() -> TerminalLimits {
    TerminalLimits {
        max_records: 3,
        max_total_bytes: 2_048,
        max_record_bytes: 512,
        max_copy_bytes: 180,
        max_search_query_bytes: 32,
        max_window_records: 2,
    }
}

fn record(index: u64, stream: LogStreamKind, text: impl Into<String>) -> LogRecord {
    LogRecord {
        id: format!("record-{index}"),
        sequence: index,
        occurred_at: format!("2026-08-10T12:00:{index:02}Z"),
        stream,
        level: LogLevel::Info,
        agent_id: Some(
            if index.is_multiple_of(2) {
                "agent-a"
            } else {
                "agent-b"
            }
            .to_string(),
        ),
        job_id: Some(format!("job-{}", index % 2)),
        text: text.into(),
        fields: BTreeMap::new(),
    }
}

#[test]
fn record_count_is_bounded_and_duplicates_are_suppressed() {
    let mut model = LogStreamModel::new(limits()).expect("valid limits");
    assert!(matches!(
        model.ingest(record(1, LogStreamKind::Runtime, "one")),
        IngestOutcome::Accepted { .. }
    ));
    assert_eq!(
        model.ingest(record(1, LogStreamKind::Runtime, "duplicate")),
        IngestOutcome::Duplicate
    );
    model.ingest(record(2, LogStreamKind::Runtime, "two"));
    model.ingest(record(3, LogStreamKind::Runtime, "three"));
    let outcome = model.ingest(record(4, LogStreamKind::Runtime, "four"));

    assert_eq!(model.len(), 3);
    assert!(model.total_bytes() <= limits().max_total_bytes);
    assert!(matches!(
        outcome,
        IngestOutcome::Accepted {
            records_evicted: 1,
            ..
        }
    ));
    assert_eq!(model.visible_window(0, 10)[0].id, "record-2");
}

#[test]
fn record_text_and_structured_fields_are_bounded() {
    let mut model = LogStreamModel::new(limits()).expect("valid limits");
    let mut oversized = record(1, LogStreamKind::Stdout, "界".repeat(1_000));
    oversized
        .fields
        .insert("huge".to_string(), json!("x".repeat(4_000)));
    let outcome = model.ingest(oversized);

    assert!(matches!(
        outcome,
        IngestOutcome::Accepted {
            record_clipped: true,
            ..
        }
    ));
    assert!(model.total_bytes() <= limits().max_record_bytes);
    let stored = model.visible_window(0, 1)[0];
    assert!(stored.text.is_char_boundary(stored.text.len()));
    assert_eq!(stored.fields.get("_truncated"), Some(&json!(true)));
}

#[test]
fn duplicate_detection_uses_the_bounded_record_identity() {
    let mut model = LogStreamModel::new(limits()).expect("valid limits");
    let mut oversized = record(1, LogStreamKind::Runtime, "first");
    oversized.id = "record-id-".repeat(100);

    assert!(matches!(
        model.ingest(oversized.clone()),
        IngestOutcome::Accepted {
            record_clipped: true,
            ..
        }
    ));
    assert_eq!(model.ingest(oversized), IngestOutcome::Duplicate);
    assert_eq!(model.len(), 1);
}

#[test]
fn pause_freezes_view_but_does_not_stop_ingestion() {
    let mut model = LogStreamModel::new(limits()).expect("valid limits");
    model.ingest(record(1, LogStreamKind::Runtime, "before pause"));
    model.pause();
    model.ingest(record(2, LogStreamKind::Tool, "during pause"));

    assert!(model.is_paused());
    assert_eq!(model.len(), 2, "ingestion continues while paused");
    assert_eq!(model.filtered_count(), 1, "view stays at pause watermark");
    assert_eq!(model.unseen_count(), 1);

    model.resume();
    assert!(!model.is_paused());
    assert_eq!(model.filtered_count(), 2);
    assert_eq!(model.unseen_count(), 0);

    model.set_following(false);
    model.ingest(record(3, LogStreamKind::Event, "scrolled away"));
    assert_eq!(model.unseen_count(), 1);
    model.jump_to_latest();
    assert!(model.is_following());
    assert_eq!(model.unseen_count(), 0);
}

#[test]
fn filtering_and_windowing_are_independent_and_bounded() {
    let mut model = LogStreamModel::new(TerminalLimits {
        max_records: 20,
        ..limits()
    })
    .expect("valid limits");
    for index in 1..=10 {
        model.ingest(record(
            index,
            if index.is_multiple_of(2) {
                LogStreamKind::Tool
            } else {
                LogStreamKind::Runtime
            },
            format!("operation {index}"),
        ));
    }
    model.set_filter(LogFilter {
        streams: BTreeSet::from([LogStreamKind::Tool]),
        levels: BTreeSet::new(),
        agent_id: Some("agent-a".to_string()),
        job_id: None,
        query: "operation".to_string(),
    });

    assert_eq!(model.filtered_count(), 5);
    assert_eq!(
        model.visible_window(0, 99).len(),
        limits().max_window_records,
        "requested windows are hard capped"
    );
    assert!(
        model
            .visible_window(0, 99)
            .iter()
            .all(|entry| entry.stream == LogStreamKind::Tool)
    );
}

#[test]
fn search_wraps_and_copy_is_bounded() {
    let mut model = LogStreamModel::new(TerminalLimits {
        max_records: 10,
        ..limits()
    })
    .expect("valid limits");
    model.ingest(record(
        1,
        LogStreamKind::Runtime,
        format!("alpha needle {}", "a".repeat(60)),
    ));
    model.ingest(record(
        2,
        LogStreamKind::Runtime,
        format!("beta {}", "b".repeat(60)),
    ));
    model.ingest(record(
        3,
        LogStreamKind::Runtime,
        format!("gamma NEEDLE {}", "c".repeat(60)),
    ));

    let first = model
        .search("needle", None, SearchDirection::Forward)
        .expect("bounded query")
        .expect("first match");
    assert_eq!(first.visible_index, 0);
    let second = model
        .search(
            "needle",
            Some(first.visible_index),
            SearchDirection::Forward,
        )
        .expect("bounded query")
        .expect("second match");
    assert_eq!(second.visible_index, 2);
    let backward = model
        .search("needle", None, SearchDirection::Backward)
        .expect("bounded query")
        .expect("backward match");
    assert_eq!(backward.visible_index, 2);

    assert_eq!(
        model.search(&"x".repeat(33), None, SearchDirection::Forward),
        Err(TerminalModelError::SearchQueryTooLong)
    );
    let copy = model.copy_visible_range(0, 3).expect("valid range");
    assert!(copy.text.len() <= limits().max_copy_bytes);
    assert!(copy.record_count > 0);
    assert!(copy.truncated);
}

#[test]
fn non_monotonic_sequence_is_visible_as_diagnostic_evidence() {
    let mut model = LogStreamModel::new(limits()).expect("valid limits");
    model.ingest(record(10, LogStreamKind::Event, "newer"));
    let outcome = model.ingest(record(9, LogStreamKind::Event, "late older record"));
    assert!(matches!(
        outcome,
        IngestOutcome::Accepted {
            non_monotonic_sequence: true,
            ..
        }
    ));
    assert_eq!(model.last_sequence(), Some(10));
}

#[test]
fn clear_affects_only_the_local_projection() {
    let mut model = LogStreamModel::new(limits()).expect("valid limits");
    model.ingest(record(1, LogStreamKind::Runtime, "local"));
    model.clear_local_view();
    assert!(model.is_empty());
    assert_eq!(model.total_bytes(), 0);
    assert_eq!(model.last_sequence(), Some(1), "resume cursor is retained");
}

#[test]
fn invalid_limits_fail_closed() {
    assert!(matches!(
        LogStreamModel::new(TerminalLimits {
            max_record_bytes: 128,
            ..limits()
        }),
        Err(TerminalModelError::InvalidLimits)
    ));
}
