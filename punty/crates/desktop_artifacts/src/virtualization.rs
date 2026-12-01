use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct TranscriptRowMetrics {
    pub id: String,
    pub height_px: f32,
}

impl TranscriptRowMetrics {
    pub const MIN_HEIGHT_PX: f32 = 1.0;

    fn bounded_height(&self) -> f32 {
        if self.height_px.is_finite() && self.height_px >= Self::MIN_HEIGHT_PX {
            self.height_px
        } else {
            Self::MIN_HEIGHT_PX
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct VirtualWindow {
    pub start: usize,
    pub end_exclusive: usize,
}

impl VirtualWindow {
    pub fn len(self) -> usize {
        self.end_exclusive.saturating_sub(self.start)
    }

    pub fn is_empty(self) -> bool {
        self.start >= self.end_exclusive
    }
}

/// Framework-neutral variable-height transcript virtualization model.
///
/// Prefix offsets are rebuilt only when row metrics change. Viewport queries are binary searches,
/// so a 10,000-row transcript does not create 10,000 UI nodes.
#[derive(Clone, Debug)]
pub struct TranscriptVirtualizer {
    rows: Vec<TranscriptRowMetrics>,
    prefix_offsets: Vec<f32>,
    overscan_px: f32,
}

impl TranscriptVirtualizer {
    pub fn new(rows: Vec<TranscriptRowMetrics>, overscan_px: f32) -> Self {
        let mut model = Self {
            rows,
            prefix_offsets: Vec::new(),
            overscan_px: bounded_non_negative(overscan_px),
        };
        model.rebuild_offsets();
        model
    }

    pub fn len(&self) -> usize {
        self.rows.len()
    }

    pub fn is_empty(&self) -> bool {
        self.rows.is_empty()
    }

    pub fn rows(&self) -> &[TranscriptRowMetrics] {
        &self.rows
    }

    pub fn total_height_px(&self) -> f32 {
        self.prefix_offsets.last().copied().unwrap_or_default()
    }

    pub fn append(&mut self, row: TranscriptRowMetrics) {
        let next = self.total_height_px() + row.bounded_height();
        self.rows.push(row);
        self.prefix_offsets.push(next);
    }

    pub fn update_height(&mut self, index: usize, height_px: f32) -> bool {
        let Some(row) = self.rows.get_mut(index) else {
            return false;
        };
        row.height_px = height_px;
        self.rebuild_offsets();
        true
    }

    pub fn visible_window(&self, scroll_y: f32, viewport_height: f32) -> VirtualWindow {
        if self.rows.is_empty() {
            return VirtualWindow {
                start: 0,
                end_exclusive: 0,
            };
        }
        let scroll_y = bounded_non_negative(scroll_y);
        let viewport_height = bounded_non_negative(viewport_height);
        let top = (scroll_y - self.overscan_px).max(0.0);
        let bottom = (scroll_y + viewport_height + self.overscan_px).min(self.total_height_px());
        let start = self
            .prefix_offsets
            .partition_point(|offset| *offset <= top)
            .saturating_sub(1)
            .min(self.rows.len());
        let end_exclusive = self
            .prefix_offsets
            .partition_point(|offset| *offset < bottom)
            .max(start + 1)
            .min(self.rows.len());
        VirtualWindow {
            start,
            end_exclusive,
        }
    }

    pub fn is_near_bottom(&self, scroll_y: f32, viewport_height: f32, threshold_px: f32) -> bool {
        let remaining = self.total_height_px()
            - bounded_non_negative(scroll_y)
            - bounded_non_negative(viewport_height);
        remaining <= bounded_non_negative(threshold_px)
    }

    pub fn bottom_scroll_offset(&self, viewport_height: f32) -> f32 {
        (self.total_height_px() - bounded_non_negative(viewport_height)).max(0.0)
    }

    fn rebuild_offsets(&mut self) {
        self.prefix_offsets.clear();
        self.prefix_offsets.reserve(self.rows.len() + 1);
        self.prefix_offsets.push(0.0);
        for row in &self.rows {
            let next =
                self.prefix_offsets.last().copied().unwrap_or_default() + row.bounded_height();
            self.prefix_offsets.push(next);
        }
    }
}

fn bounded_non_negative(value: f32) -> f32 {
    if value.is_finite() {
        value.max(0.0)
    } else {
        0.0
    }
}
