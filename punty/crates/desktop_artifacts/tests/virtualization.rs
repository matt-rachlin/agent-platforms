use desktop_artifacts::{TranscriptRowMetrics, TranscriptVirtualizer};

#[test]
fn ten_thousand_rows_produce_a_bounded_visible_window() {
    let rows = (0..10_000)
        .map(|index| TranscriptRowMetrics {
            id: format!("event-{index:05}"),
            height_px: 24.0 + (index % 5) as f32 * 4.0,
        })
        .collect();
    let model = TranscriptVirtualizer::new(rows, 120.0);

    assert_eq!(model.len(), 10_000);
    assert!(model.total_height_px() > 300_000.0);

    for scroll_y in [0.0, 20_000.0, 150_000.0, model.total_height_px() - 900.0] {
        let window = model.visible_window(scroll_y, 900.0);
        assert!(!window.is_empty());
        assert!(
            window.len() < 64,
            "window was unexpectedly large: {window:?}"
        );
        assert!(window.end_exclusive <= 10_000);
    }
}

#[test]
fn append_and_height_update_preserve_bottom_follow_contract() {
    let mut model = TranscriptVirtualizer::new(
        vec![
            TranscriptRowMetrics {
                id: "a".to_string(),
                height_px: 100.0,
            },
            TranscriptRowMetrics {
                id: "b".to_string(),
                height_px: 100.0,
            },
        ],
        20.0,
    );
    assert_eq!(model.bottom_scroll_offset(150.0), 50.0);
    assert!(model.is_near_bottom(48.0, 150.0, 4.0));

    model.append(TranscriptRowMetrics {
        id: "c".to_string(),
        height_px: 80.0,
    });
    assert_eq!(model.bottom_scroll_offset(150.0), 130.0);
    assert!(model.update_height(1, 140.0));
    assert_eq!(model.bottom_scroll_offset(150.0), 170.0);
    assert!(!model.update_height(99, 10.0));
}

#[test]
fn invalid_metrics_are_bounded_instead_of_poisoning_layout() {
    let model = TranscriptVirtualizer::new(
        vec![
            TranscriptRowMetrics {
                id: "nan".to_string(),
                height_px: f32::NAN,
            },
            TranscriptRowMetrics {
                id: "negative".to_string(),
                height_px: -10.0,
            },
        ],
        f32::INFINITY,
    );
    assert_eq!(model.total_height_px(), 2.0);
    assert_eq!(model.visible_window(f32::NAN, 10.0).len(), 2);
}
