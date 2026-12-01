use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};

use desktop_components::{
    UiEventSink, UiFrameObserver, UiInteraction, UiNode, UiTreeListener, UiTreeSource,
    UiTreeSubscription,
};
use desktop_theme::{IconRegistry, ThemeTokens};
use futures::{StreamExt, channel::mpsc};
use gpui::{
    App, AppContext, Bounds, KeyBinding, WindowBounds, WindowOptions, actions, point, px, size,
};
use gpui_platform::application;

use crate::{
    automation, interpreter,
    interpreter::{UiTreeView, UiTreeViewConfig},
    text_input,
};

actions!(punty_navigation, [FocusNext, FocusPrevious]);

/// Framework-neutral native window configuration.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct WindowSpec {
    pub title: String,
    pub app_id: String,
    pub width: u16,
    pub height: u16,
    /// Restored global compositor position. `None` centers the window.
    pub origin: Option<WindowOrigin>,
    /// Opens maximized while retaining width/height/origin as restore bounds.
    pub maximized: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct WindowOrigin {
    pub x_px: i32,
    pub y_px: i32,
}

impl WindowSpec {
    pub fn new(title: impl Into<String>, app_id: impl Into<String>) -> Self {
        Self {
            title: title.into(),
            app_id: app_id.into(),
            width: 1_440,
            height: 960,
            origin: None,
            maximized: false,
        }
    }

    fn validate(&self) -> Result<(), AdapterError> {
        if self.title.trim().is_empty() {
            return Err(AdapterError::InvalidWindowSpec("title cannot be empty"));
        }
        if self.app_id.trim().is_empty()
            || !self
                .app_id
                .chars()
                .all(|character| character.is_ascii_alphanumeric() || ".-_".contains(character))
        {
            return Err(AdapterError::InvalidWindowSpec(
                "app_id must be a non-empty desktop application identifier",
            ));
        }
        if self.width < 320 || self.height < 240 {
            return Err(AdapterError::InvalidWindowSpec(
                "window dimensions must be at least 320 by 240",
            ));
        }
        Ok(())
    }
}

impl Default for WindowSpec {
    fn default() -> Self {
        Self::new("Punty", "dev.punty.Desktop")
    }
}

#[derive(Debug)]
pub enum AdapterError {
    InvalidWindowSpec(&'static str),
    InvalidTheme(desktop_theme::ThemeValidationError),
    InvalidUiTree(desktop_components::UiTreeValidationError),
    WindowOpen(String),
    Automation(String),
}

impl std::fmt::Display for AdapterError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidWindowSpec(message) => write!(formatter, "invalid window spec: {message}"),
            Self::InvalidTheme(error) => write!(formatter, "invalid desktop theme: {error}"),
            Self::InvalidUiTree(error) => write!(formatter, "invalid UI tree: {error}"),
            Self::WindowOpen(error) => write!(formatter, "failed to open native window: {error}"),
            Self::Automation(error) => {
                write!(formatter, "native UI automation unavailable: {error}")
            }
        }
    }
}

impl std::error::Error for AdapterError {}

/// Native app/window adapter. It is intentionally ignorant of product widgets
/// and control-plane behavior.
#[derive(Clone, Debug)]
pub struct DesktopWindowAdapter {
    theme: ThemeTokens,
    icons: IconRegistry,
}

impl DesktopWindowAdapter {
    pub fn new(theme: ThemeTokens, icons: IconRegistry) -> Self {
        Self { theme, icons }
    }

    /// Starts the native application event loop and blocks until it exits.
    ///
    /// The tree and theme are validated before the compositor is contacted, so
    /// contract errors remain deterministic even on a headless machine.
    pub fn run(
        self,
        spec: WindowSpec,
        root: UiNode,
        sink: Arc<dyn UiEventSink>,
    ) -> Result<(), AdapterError> {
        self.run_internal(spec, InitialTree::Static(Box::new(root)), sink, None)
    }

    /// Runs a push-driven tree source. Notifications wake the application
    /// through a channel-backed foreground task; there is no timer or polling
    /// loop. The observer runs on the GPUI thread and must be nonblocking.
    pub fn run_live(
        self,
        spec: WindowSpec,
        source: Arc<dyn UiTreeSource>,
        sink: Arc<dyn UiEventSink>,
        observer: Arc<dyn UiFrameObserver>,
    ) -> Result<(), AdapterError> {
        self.run_internal(spec, InitialTree::Live { source }, sink, Some(observer))
    }

    fn run_internal(
        self,
        spec: WindowSpec,
        initial_tree: InitialTree,
        sink: Arc<dyn UiEventSink>,
        observer: Option<Arc<dyn UiFrameObserver>>,
    ) -> Result<(), AdapterError> {
        spec.validate()?;
        self.theme.validate().map_err(AdapterError::InvalidTheme)?;
        let (_automation_server, mut automation_receiver) =
            automation::AutomationServer::start_from_environment()
                .map_err(AdapterError::Automation)?;

        let (live_parts, receiver) = match initial_tree {
            InitialTree::Static(root) => {
                root.validate().map_err(AdapterError::InvalidUiTree)?;
                (
                    LiveParts {
                        root: *root,
                        revision: 0,
                        source: None,
                        subscription: None,
                    },
                    None,
                )
            }
            InitialTree::Live { source } => {
                let (listener, wake_stream) = live_wake_channel();
                let subscription = source.subscribe(listener);
                // Subscribe before the first read so a mutation racing startup
                // is either included here or leaves a queued wake behind.
                let initial = source.snapshot();
                initial
                    .root
                    .validate()
                    .map_err(AdapterError::InvalidUiTree)?;
                (
                    LiveParts {
                        root: initial.root,
                        revision: initial.revision,
                        source: Some(source),
                        subscription: Some(subscription),
                    },
                    Some(wake_stream),
                )
            }
        };

        let open_error = Arc::new(Mutex::new(None));
        let error_slot = Arc::clone(&open_error);
        application().run(move |cx: &mut App| {
            cx.bind_keys([
                KeyBinding::new("tab", FocusNext, None),
                KeyBinding::new("shift-tab", FocusPrevious, None),
            ]);
            interpreter::bind_keys(cx);
            text_input::bind_keys(cx);

            let restored_size = size(px(f32::from(spec.width)), px(f32::from(spec.height)));
            let bounds = spec.origin.map_or_else(
                || Bounds::centered(None, restored_size, cx),
                |origin| {
                    Bounds::new(
                        point(px(origin.x_px as f32), px(origin.y_px as f32)),
                        restored_size,
                    )
                },
            );
            let window_bounds = if spec.maximized {
                WindowBounds::Maximized(bounds)
            } else {
                WindowBounds::Windowed(bounds)
            };
            let mut receiver = receiver;
            let result = cx.open_window(
                WindowOptions {
                    window_bounds: Some(window_bounds),
                    app_id: Some(spec.app_id.clone()),
                    ..Default::default()
                },
                move |window, cx| {
                    window.set_window_title(&spec.title);
                    let view = cx.new(|cx| {
                        UiTreeView::new(
                            UiTreeViewConfig {
                                root: live_parts.root,
                                tree_revision: live_parts.revision,
                                source: live_parts.source,
                                subscription: live_parts.subscription,
                                observer,
                                theme: self.theme,
                                icons: self.icons,
                                sink,
                            },
                            window,
                            cx,
                        )
                    });
                    if let Some(mut wake_stream) = receiver.take() {
                        let weak_view = view.downgrade();
                        window
                            .spawn(cx, async move |cx| {
                                while wake_stream.receiver.next().await.is_some() {
                                    wake_stream.begin_refresh();
                                    let refreshed = cx.update(|window, app| {
                                        weak_view
                                            .update(app, |view, view_cx| {
                                                view.refresh_from_source(window, view_cx)
                                            })
                                            .is_ok()
                                    });
                                    if !matches!(refreshed, Ok(true)) {
                                        break;
                                    }
                                }
                            })
                            .detach();
                    }
                    if let Some(mut interactions) = automation_receiver.take() {
                        let weak_view = view.downgrade();
                        window
                            .spawn(cx, async move |cx| {
                                while let Some(envelope) = interactions.next().await {
                                    let sequence = envelope.request.sequence;
                                    let is_key = matches!(
                                        &envelope.request.interaction,
                                        UiInteraction::Key { .. }
                                    );
                                    let response = if is_key {
                                        cx.update(|window, app| {
                                            let revision = weak_view
                                                .upgrade()
                                                .map_or(0, |view| view.read(app).tree_revision());
                                            UiTreeView::drive_key_interaction(
                                                envelope.request.clone(),
                                                revision,
                                                window,
                                                app,
                                            )
                                        })
                                        .ok()
                                    } else {
                                        cx.update(|window, app| {
                                            weak_view.update(app, |view, view_cx| {
                                                view.drive_interaction(
                                                    envelope.request.clone(),
                                                    window,
                                                    view_cx,
                                                )
                                            })
                                        })
                                        .ok()
                                        .and_then(Result::ok)
                                    };
                                    let response = response.unwrap_or_else(|| {
                                        desktop_components::UiInteractionResponse::failure(
                                            sequence,
                                            0,
                                            "native UI window closed during interaction",
                                        )
                                    });
                                    envelope.respond(response);
                                }
                            })
                            .detach();
                    }
                    view
                },
            );
            if let Err(error) = result {
                *error_slot.lock().expect("adapter error slot poisoned") = Some(error.to_string());
                cx.quit();
                return;
            }
            cx.activate(true);
        });

        if let Some(message) = open_error
            .lock()
            .expect("adapter error slot poisoned")
            .take()
        {
            Err(AdapterError::WindowOpen(message))
        } else {
            Ok(())
        }
    }
}

enum InitialTree {
    Static(Box<UiNode>),
    Live { source: Arc<dyn UiTreeSource> },
}

struct LiveParts {
    root: UiNode,
    revision: u64,
    source: Option<Arc<dyn UiTreeSource>>,
    subscription: Option<UiTreeSubscription>,
}

struct LiveWakeStream {
    receiver: mpsc::UnboundedReceiver<()>,
    notification_pending: Arc<AtomicBool>,
}

impl LiveWakeStream {
    fn begin_refresh(&self) {
        self.notification_pending.store(false, Ordering::Release);
    }
}

fn live_wake_channel() -> (UiTreeListener, LiveWakeStream) {
    let (sender, receiver) = mpsc::unbounded();
    let notification_pending = Arc::new(AtomicBool::new(false));
    let listener_pending = Arc::clone(&notification_pending);
    let listener = Arc::new(move || {
        // Coalesce a notification burst to one pending snapshot. The flag is
        // cleared immediately before the UI-thread read, avoiding an unbounded
        // wake queue without polling.
        if !listener_pending.swap(true, Ordering::AcqRel) && sender.unbounded_send(()).is_err() {
            listener_pending.store(false, Ordering::Release);
        }
    });
    (
        listener,
        LiveWakeStream {
            receiver,
            notification_pending,
        },
    )
}

impl Default for DesktopWindowAdapter {
    fn default() -> Self {
        Self::new(ThemeTokens::default(), IconRegistry::instrument_panel())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_window_contract_is_valid() {
        assert!(WindowSpec::default().validate().is_ok());
    }

    #[test]
    fn window_contract_rejects_unsafe_identity() {
        let spec = WindowSpec {
            app_id: "bad id/with spaces".into(),
            ..WindowSpec::default()
        };
        assert!(matches!(
            spec.validate(),
            Err(AdapterError::InvalidWindowSpec(_))
        ));
    }

    #[test]
    fn restored_maximized_window_contract_is_valid() {
        let spec = WindowSpec {
            origin: Some(WindowOrigin {
                x_px: -1_120,
                y_px: 48,
            }),
            width: 1_600,
            height: 1_000,
            maximized: true,
            ..WindowSpec::default()
        };

        assert!(spec.validate().is_ok());
        assert_eq!(spec.origin.expect("restored origin").x_px, -1_120);
        assert!(spec.maximized);
    }

    #[test]
    fn notification_bursts_coalesce_until_the_refresh_begins() {
        let (listener, mut wake_stream) = live_wake_channel();
        listener();
        listener();
        listener();
        assert_eq!(wake_stream.receiver.try_recv(), Ok(()));
        assert_eq!(
            wake_stream.receiver.try_recv(),
            Err(mpsc::TryRecvError::Empty)
        );

        wake_stream.begin_refresh();
        listener();
        assert_eq!(wake_stream.receiver.try_recv(), Ok(()));
    }
}
