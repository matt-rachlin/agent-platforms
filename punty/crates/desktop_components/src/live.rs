use std::sync::Arc;

use serde::{Deserialize, Serialize};

use crate::UiNode;

/// Immutable, monotonically versioned tree returned by a live composition
/// source. Revisions let adapters coalesce duplicate notifications without
/// continuously polling the source.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiTreeSnapshot {
    pub revision: u64,
    pub root: UiNode,
}

impl UiTreeSnapshot {
    pub fn new(revision: u64, root: UiNode) -> Self {
        Self { revision, root }
    }
}

/// Thread-safe wake callback installed by a framework adapter.
pub type UiTreeListener = Arc<dyn Fn() + Send + Sync + 'static>;

/// Drop guard returned by [`UiTreeSource::subscribe`]. Sources wrap their own
/// listener-removal operation in this framework-neutral guard.
pub struct UiTreeSubscription {
    cancel: Option<Box<dyn FnOnce() + Send + 'static>>,
}

impl UiTreeSubscription {
    pub fn new(cancel: impl FnOnce() + Send + 'static) -> Self {
        Self {
            cancel: Some(Box::new(cancel)),
        }
    }

    pub fn detached() -> Self {
        Self { cancel: None }
    }

    pub fn cancel(mut self) {
        if let Some(cancel) = self.cancel.take() {
            cancel();
        }
    }
}

impl Drop for UiTreeSubscription {
    fn drop(&mut self) {
        if let Some(cancel) = self.cancel.take() {
            cancel();
        }
    }
}

/// Push-driven source for the current declarative UI tree.
///
/// `snapshot` must be a bounded clone/read operation. `subscribe` may invoke
/// its listener from any thread and must never block on the UI thread. A
/// notification means "a newer snapshot may exist"; duplicate notifications
/// are valid and adapters deduplicate by revision.
pub trait UiTreeSource: Send + Sync + 'static {
    fn snapshot(&self) -> UiTreeSnapshot;
    fn subscribe(&self, listener: UiTreeListener) -> UiTreeSubscription;
}

/// Framework-neutral placement evidence captured after a native frame has
/// actually crossed the render/present boundary.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiWindowState {
    pub x_px: i32,
    pub y_px: i32,
    pub width_px: u32,
    pub height_px: u32,
    pub maximized: bool,
    pub fullscreen: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct UiFramePresented {
    pub frame_sequence: u64,
    pub tree_revision: u64,
    pub first_presented: bool,
    pub viewport_width_px: u32,
    pub viewport_height_px: u32,
    pub window: UiWindowState,
}

/// Fast, nonblocking post-present hook. Screenshot readiness and placement
/// persistence should enqueue or atomically record evidence here; they must not
/// perform filesystem, transport, or other blocking work on the UI thread.
pub trait UiFrameObserver: Send + Sync + 'static {
    fn frame_presented(&self, frame: UiFramePresented);
}

impl<F> UiFrameObserver for F
where
    F: Fn(UiFramePresented) + Send + Sync + 'static,
{
    fn frame_presented(&self, frame: UiFramePresented) {
        self(frame);
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub struct NoopUiFrameObserver;

impl UiFrameObserver for NoopUiFrameObserver {
    fn frame_presented(&self, _: UiFramePresented) {}
}

#[cfg(test)]
mod tests {
    use std::sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    };

    use super::*;

    #[test]
    fn subscription_cancels_exactly_once_on_drop_or_explicit_cancel() {
        let drops = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&drops);
        UiTreeSubscription::new(move || {
            counter.fetch_add(1, Ordering::SeqCst);
        })
        .cancel();
        assert_eq!(drops.load(Ordering::SeqCst), 1);

        let counter = Arc::clone(&drops);
        drop(UiTreeSubscription::new(move || {
            counter.fetch_add(1, Ordering::SeqCst);
        }));
        assert_eq!(drops.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn frame_observer_closure_receives_owned_evidence() {
        let seen = Arc::new(AtomicUsize::new(0));
        let captured = Arc::clone(&seen);
        let observer = move |frame: UiFramePresented| {
            assert!(frame.first_presented);
            captured.store(frame.frame_sequence as usize, Ordering::SeqCst);
        };
        observer.frame_presented(UiFramePresented {
            frame_sequence: 1,
            tree_revision: 7,
            first_presented: true,
            viewport_width_px: 1_440,
            viewport_height_px: 960,
            window: UiWindowState::default(),
        });
        assert_eq!(seen.load(Ordering::SeqCst), 1);
    }
}
