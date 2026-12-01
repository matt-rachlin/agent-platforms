use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, Weak};

use desktop_artifacts::{ArtifactRendererRegistry, MessageRendererRegistry};
use desktop_components::{
    UiEvent, UiEventSink, UiNode, UiRole, UiTreeListener, UiTreeSnapshot, UiTreeSource,
    UiTreeSubscription,
};
use desktop_shell::{
    ConfigPageRegistry, LayoutDocument, LayoutError, LayoutRepository, ShellError, WidgetRegistry,
    WidgetRegistryError, WorkbenchShell,
};
use desktop_state::{ActionDispatcher, DesktopReadModel, DesktopStore, StateUpdate};
use thiserror::Error;

use crate::DesktopPersistence;

pub const DEFAULT_LAYOUT_ID: &str = "default-workbench";
pub const FOCUS_LAYOUT_ID: &str = "focus-transcript";
const DEFAULT_LAYOUT: &str = include_str!("../../../assets/desktop/layouts/default-workbench.ron");
const FOCUS_LAYOUT: &str = include_str!("../../../assets/desktop/layouts/focus-transcript.ron");

type InvalidationListener = Arc<dyn Fn() + Send + Sync + 'static>;

/// Thread-safe redraw signal shared by the effect coordinator, shell event bridge, and native
/// tree source. It carries no product state; subscribers always pull a fresh immutable snapshot.
#[derive(Clone, Default)]
pub struct UiInvalidationHub {
    inner: Arc<UiInvalidationInner>,
}

#[derive(Default)]
struct UiInvalidationInner {
    next_listener: AtomicU64,
    revision: AtomicU64,
    listeners: Mutex<BTreeMap<u64, InvalidationListener>>,
}

impl std::fmt::Debug for UiInvalidationHub {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("UiInvalidationHub")
            .field("listener_count", &self.listener_count())
            .finish()
    }
}

impl UiInvalidationHub {
    pub fn subscribe(&self, listener: InvalidationListener) -> UiInvalidationSubscription {
        let id = self.inner.next_listener.fetch_add(1, Ordering::Relaxed);
        if let Ok(mut listeners) = self.inner.listeners.lock() {
            listeners.insert(id, listener);
        }
        UiInvalidationSubscription {
            id,
            owner: Arc::downgrade(&self.inner),
        }
    }

    pub fn invalidate(&self) {
        let _ = self
            .inner
            .revision
            .fetch_update(Ordering::AcqRel, Ordering::Acquire, |revision| {
                Some(revision.saturating_add(1))
            });
        let listeners = self
            .inner
            .listeners
            .lock()
            .map(|listeners| listeners.values().cloned().collect::<Vec<_>>())
            .unwrap_or_default();
        for listener in listeners {
            // Adapter observers are outside the application lock graph. A broken observer must
            // not terminate an SSE/effect task or prevent the remaining observers from running.
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| listener()));
        }
    }

    pub fn revision(&self) -> u64 {
        self.inner.revision.load(Ordering::Acquire)
    }

    fn listener_count(&self) -> usize {
        self.inner
            .listeners
            .lock()
            .map(|listeners| listeners.len())
            .unwrap_or_default()
    }
}

/// Removes one redraw observer on drop, so a closed window cannot retain GPUI callbacks.
pub struct UiInvalidationSubscription {
    id: u64,
    owner: Weak<UiInvalidationInner>,
}

impl Drop for UiInvalidationSubscription {
    fn drop(&mut self) {
        if let Some(owner) = self.owner.upgrade()
            && let Ok(mut listeners) = owner.listeners.lock()
        {
            listeners.remove(&self.id);
        }
    }
}

/// All extension registries assembled at the single application composition root.
pub struct WorkbenchRegistries {
    pub widgets: WidgetRegistry,
    pub config_pages: ConfigPageRegistry,
    pub messages: MessageRendererRegistry,
    pub artifacts: ArtifactRendererRegistry,
}

impl WorkbenchRegistries {
    pub fn production() -> Result<Self, CompositionError> {
        let mut widgets = WidgetRegistry::default();
        desktop_widgets::register_workbench_widgets(&mut widgets)?;
        let mut config_pages = ConfigPageRegistry::default();
        desktop_widgets::register_config_pages(&mut config_pages)?;
        Ok(Self {
            widgets,
            config_pages,
            messages: MessageRendererRegistry::with_safe_defaults(),
            artifacts: ArtifactRendererRegistry::with_safe_defaults(),
        })
    }
}

/// A modular workbench composition. The shell contains widget instances resolved through the
/// registry; this type never matches on concrete panes.
pub struct WorkbenchComposition {
    registries: WorkbenchRegistries,
    shell: Arc<Mutex<WorkbenchShell>>,
    invalidation: UiInvalidationHub,
}

impl WorkbenchComposition {
    pub fn new(
        layout: LayoutDocument,
        registries: WorkbenchRegistries,
    ) -> Result<Self, CompositionError> {
        Self::new_with_invalidation(layout, registries, UiInvalidationHub::default())
    }

    pub fn new_with_invalidation(
        layout: LayoutDocument,
        registries: WorkbenchRegistries,
        invalidation: UiInvalidationHub,
    ) -> Result<Self, CompositionError> {
        let shell = WorkbenchShell::instantiate(layout, &registries.widgets)?;
        Ok(Self {
            registries,
            shell: Arc::new(Mutex::new(shell)),
            invalidation,
        })
    }

    pub fn production(layout: LayoutDocument) -> Result<Self, CompositionError> {
        Self::new(layout, WorkbenchRegistries::production()?)
    }

    pub fn production_with_invalidation(
        layout: LayoutDocument,
        invalidation: UiInvalidationHub,
    ) -> Result<Self, CompositionError> {
        Self::new_with_invalidation(layout, WorkbenchRegistries::production()?, invalidation)
    }

    pub fn registries(&self) -> &WorkbenchRegistries {
        &self.registries
    }

    pub fn render(&self, state: &DesktopReadModel) -> Result<UiNode, CompositionError> {
        self.shell
            .lock()
            .map_err(|_| CompositionError::PoisonedShell)
            .map(|mut shell| shell.render(state))
    }

    pub fn event_sink(
        &self,
        dispatcher: Arc<dyn ActionDispatcher>,
        store: Arc<DesktopStore>,
    ) -> Arc<dyn UiEventSink> {
        Arc::new(WorkbenchEventSink {
            shell: Arc::clone(&self.shell),
            dispatcher,
            store,
            invalidation: self.invalidation.clone(),
        })
    }

    pub fn invalidation(&self) -> &UiInvalidationHub {
        &self.invalidation
    }

    pub fn live_source(self: &Arc<Self>, store: Arc<DesktopStore>) -> Arc<dyn UiTreeSource> {
        Arc::new(WorkbenchTreeSource {
            composition: Arc::clone(self),
            store,
        })
    }

    pub fn layout(&self) -> Result<LayoutDocument, CompositionError> {
        self.shell
            .lock()
            .map_err(|_| CompositionError::PoisonedShell)
            .map(|shell| shell.layout().clone())
    }
}

struct WorkbenchTreeSource {
    composition: Arc<WorkbenchComposition>,
    store: Arc<DesktopStore>,
}

impl UiTreeSource for WorkbenchTreeSource {
    fn snapshot(&self) -> UiTreeSnapshot {
        let revision = self.composition.invalidation.revision();
        let root = self
            .store
            .snapshot()
            .map_err(|error| error.to_string())
            .and_then(|state| {
                self.composition
                    .render(&state)
                    .map_err(|error| error.to_string())
            })
            .unwrap_or_else(render_failure_tree);
        UiTreeSnapshot::new(revision, root)
    }

    fn subscribe(&self, listener: UiTreeListener) -> UiTreeSubscription {
        let subscription = self.composition.invalidation.subscribe(listener);
        UiTreeSubscription::new(move || drop(subscription))
    }
}

fn render_failure_tree(reason: String) -> UiNode {
    UiNode::panel(
        "desktop.render-failure",
        "Workbench unavailable",
        Some("The native projection could not be rendered.".into()),
        vec![UiNode::text(reason).with_role(UiRole::Alert)],
    )
    .with_role(UiRole::Application)
}

struct WorkbenchEventSink {
    shell: Arc<Mutex<WorkbenchShell>>,
    dispatcher: Arc<dyn ActionDispatcher>,
    store: Arc<DesktopStore>,
    invalidation: UiInvalidationHub,
}

impl UiEventSink for WorkbenchEventSink {
    fn emit(&self, event: UiEvent) {
        let action = self
            .shell
            .lock()
            .ok()
            .and_then(|mut shell| shell.handle_event(&event));
        // Some events only update widget-local presentation state (draft text, filters, tabs),
        // so redraw independently of whether they produce a domain action.
        self.invalidation.invalidate();
        if let Some(action) = action {
            let operation = action.operation_identity();
            if let Err(error) = self.dispatcher.dispatch(action) {
                let _ = self.store.apply(StateUpdate::DispatchFailed {
                    operation,
                    reason: error.message,
                });
                self.invalidation.invalidate();
            }
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum LayoutRequest {
    ShippedDefault,
    ShippedFocus,
    Persisted(String),
    Path(PathBuf),
}

impl LayoutRequest {
    pub fn parse(value: &str) -> Self {
        match value {
            DEFAULT_LAYOUT_ID => Self::ShippedDefault,
            FOCUS_LAYOUT_ID => Self::ShippedFocus,
            value if Path::new(value).is_file() || value.contains(std::path::MAIN_SEPARATOR) => {
                Self::Path(PathBuf::from(value))
            }
            value => Self::Persisted(value.to_owned()),
        }
    }
}

pub fn load_layout(
    request: LayoutRequest,
    persistence: Option<&DesktopPersistence>,
) -> Result<LayoutDocument, CompositionError> {
    match request {
        LayoutRequest::ShippedDefault => {
            LayoutDocument::parse_ron(DEFAULT_LAYOUT).map_err(Into::into)
        }
        LayoutRequest::ShippedFocus => LayoutDocument::parse_ron(FOCUS_LAYOUT).map_err(Into::into),
        LayoutRequest::Persisted(id) => persistence
            .ok_or_else(|| CompositionError::MissingLayout(id.clone()))
            .and_then(|persistence| {
                LayoutRepository::new(persistence.layout_directory())
                    .load(&id)
                    .map_err(Into::into)
            }),
        LayoutRequest::Path(path) => {
            let source =
                fs::read_to_string(&path).map_err(|source| CompositionError::LayoutIo {
                    path: path.clone(),
                    source,
                })?;
            LayoutDocument::parse_ron(&source).map_err(Into::into)
        }
    }
}

pub fn persist_layout(
    layout: &LayoutDocument,
    persistence: &DesktopPersistence,
) -> Result<(), CompositionError> {
    let directory = persistence.prepare_layout_directory()?;
    LayoutRepository::new(&directory).save(layout)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let path = directory.join(format!("{}.ron", layout.id));
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))
            .map_err(|source| CompositionError::LayoutIo { path, source })?;
    }
    Ok(())
}

#[derive(Debug, Error)]
pub enum CompositionError {
    #[error(transparent)]
    WidgetRegistry(#[from] WidgetRegistryError),
    #[error(transparent)]
    ConfigRegistry(#[from] desktop_shell::ConfigRegistryError),
    #[error(transparent)]
    Shell(#[from] ShellError),
    #[error(transparent)]
    Layout(#[from] LayoutError),
    #[error(transparent)]
    Persistence(#[from] crate::PersistenceError),
    #[error("layout I/O failed at {path}: {source}")]
    LayoutIo {
        path: PathBuf,
        source: std::io::Error,
    },
    #[error("persisted layout {0} is unavailable")]
    MissingLayout(String),
    #[error("workbench shell lock was poisoned")]
    PoisonedShell,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn production_composition_uses_all_plugin_registries() {
        let composition = WorkbenchComposition::production(
            load_layout(LayoutRequest::ShippedDefault, None).expect("layout"),
        )
        .expect("composition");
        assert!(composition.registries().widgets.descriptors().len() >= 12);
        assert!(composition.registries().config_pages.descriptors().len() >= 5);
        assert!(composition.registries().messages.descriptors().len() >= 10);
        assert!(composition.registries().artifacts.descriptors().len() >= 5);
        composition
            .render(&DesktopReadModel::default())
            .expect("render")
            .validate()
            .expect("valid UI tree");
    }

    #[test]
    fn both_shipped_layouts_use_the_same_composition() {
        for request in [LayoutRequest::ShippedDefault, LayoutRequest::ShippedFocus] {
            let layout = load_layout(request, None).expect("layout");
            WorkbenchComposition::production(layout).expect("composition");
        }
    }

    #[test]
    fn invalidation_subscription_is_removed_on_drop() {
        let hub = UiInvalidationHub::default();
        let count = Arc::new(AtomicU64::new(0));
        let observed = Arc::clone(&count);
        let subscription = hub.subscribe(Arc::new(move || {
            observed.fetch_add(1, Ordering::Relaxed);
        }));
        hub.invalidate();
        assert_eq!(count.load(Ordering::Relaxed), 1);
        drop(subscription);
        hub.invalidate();
        assert_eq!(count.load(Ordering::Relaxed), 1);
    }

    #[test]
    fn live_source_versions_each_invalidation() {
        let composition = Arc::new(
            WorkbenchComposition::production(
                load_layout(LayoutRequest::ShippedFocus, None).expect("layout"),
            )
            .expect("composition"),
        );
        let source = composition.live_source(Arc::new(DesktopStore::default()));
        assert_eq!(source.snapshot().revision, 0);
        composition.invalidation().invalidate();
        let snapshot = source.snapshot();
        assert_eq!(snapshot.revision, 1);
        snapshot.root.validate().expect("valid live tree");
    }

    #[test]
    fn event_sink_surfaces_synchronous_dispatch_failures_in_shared_state() {
        struct FailingDispatcher;

        impl ActionDispatcher for FailingDispatcher {
            fn dispatch(
                &self,
                _action: desktop_state::DesktopAction,
            ) -> Result<desktop_state::ActionId, desktop_state::DispatchError> {
                Err(desktop_state::DispatchError {
                    message: "dispatcher stopped".into(),
                })
            }
        }

        let composition = WorkbenchComposition::production(
            load_layout(LayoutRequest::ShippedFocus, None).expect("layout"),
        )
        .expect("composition");
        let store = Arc::new(DesktopStore::default());
        let sink = composition.event_sink(Arc::new(FailingDispatcher), Arc::clone(&store));
        sink.emit(UiEvent::Activated {
            source: desktop_components::UiId::from("rail.settings"),
            action: desktop_components::UiActionId::from("shell.section:settings"),
        });
        let failure = store
            .snapshot()
            .expect("snapshot")
            .latest_dispatch_failure
            .expect("visible dispatch failure");
        assert_eq!(
            failure.operation.kind,
            desktop_state::OperationKind::SwitchConfigPage
        );
        assert_eq!(failure.reason, "dispatcher stopped");
    }
}
