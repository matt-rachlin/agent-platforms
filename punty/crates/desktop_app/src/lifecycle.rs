use std::sync::Arc;

use desktop_api::PuntyApi;
use desktop_components::{UiEventSink, UiNode, UiTreeSource};
use desktop_shell::LayoutDocument;
use desktop_state::{
    ActionDispatcher, ConnectionState, DesktopReadModel, DesktopStore, LocalPreferences,
    StateUpdate, StoreError,
};
use thiserror::Error;
use tokio::runtime::{Builder, Runtime};

use crate::{
    BootstrapReport, BootstrapSelection, CompositionError, DesktopPersistence, DesktopSession,
    EffectCoordinator, EffectError, UiInvalidationHub, WorkbenchComposition,
};

/// Owns the non-GPUI application lifecycle while the native adapter runs on the main thread.
/// The Python service remains authoritative; this object only holds query projections and effects.
pub struct DesktopApplication {
    store: Arc<DesktopStore>,
    composition: Arc<WorkbenchComposition>,
    effects: Arc<EffectCoordinator>,
    bootstrap: Option<BootstrapReport>,
    startup_error: Option<String>,
    // Declared last so all handles/effect owners are dropped before Tokio shuts down.
    _runtime: Runtime,
}

impl DesktopApplication {
    pub fn bootstrap(
        api: Arc<dyn PuntyApi>,
        layout: LayoutDocument,
        persistence: Option<Arc<DesktopPersistence>>,
        session: DesktopSession,
    ) -> Result<Self, ApplicationError> {
        let runtime = build_runtime()?;
        let store = Arc::new(DesktopStore::default());
        let selection = BootstrapSelection::from(&session.selection);
        let bootstrap = runtime.block_on(crate::bootstrap_store(&*api, &store, &selection));
        let (report, startup_error) = match bootstrap {
            Ok(report) => (Some(report), None),
            Err(error) => {
                let reason = error.to_string();
                store.apply(StateUpdate::Connection(ConnectionState::Failed {
                    reason: reason.clone(),
                }))?;
                (None, Some(reason))
            }
        };
        if let Some(persistence) = persistence.as_ref() {
            let preferences = persistence.load_preferences()?;
            store.apply(StateUpdate::LocalPreferencesLoaded(LocalPreferences {
                endpoint: preferences.endpoint,
                theme_id: preferences.theme_id,
                layout_id: preferences.layout_id,
                density_id: preferences.density_id,
                notifications_enabled: preferences.notifications_enabled,
                log_level: preferences.log_level,
            }))?;
        }
        let invalidation = UiInvalidationHub::default();
        let effects = Arc::new(EffectCoordinator::with_invalidation(
            runtime.handle().clone(),
            api,
            Arc::clone(&store),
            persistence.clone(),
            invalidation.clone(),
        ));
        if let Some(run_id) = report
            .as_ref()
            .and_then(|report| report.selected_run_id.clone())
        {
            effects.start_stream(run_id);
        }
        Ok(Self {
            store,
            composition: Arc::new(WorkbenchComposition::production_with_invalidation(
                layout,
                invalidation,
            )?),
            effects,
            bootstrap: report,
            startup_error,
            _runtime: runtime,
        })
    }

    /// Uses a deterministic pre-projected model with the exact production shell and dispatcher.
    /// This is a screenshot/test input, not an alternate lifecycle implementation.
    pub fn seeded(
        api: Arc<dyn PuntyApi>,
        layout: LayoutDocument,
        model: DesktopReadModel,
        persistence: Option<Arc<DesktopPersistence>>,
    ) -> Result<Self, ApplicationError> {
        let runtime = build_runtime()?;
        let store = Arc::new(DesktopStore::new(model));
        let invalidation = UiInvalidationHub::default();
        let effects = Arc::new(EffectCoordinator::with_invalidation(
            runtime.handle().clone(),
            api,
            Arc::clone(&store),
            persistence.clone(),
            invalidation.clone(),
        ));
        Ok(Self {
            store,
            composition: Arc::new(WorkbenchComposition::production_with_invalidation(
                layout,
                invalidation,
            )?),
            effects,
            bootstrap: None,
            startup_error: None,
            _runtime: runtime,
        })
    }

    pub fn store(&self) -> &Arc<DesktopStore> {
        &self.store
    }

    pub fn dispatcher(&self) -> Arc<dyn ActionDispatcher> {
        self.effects.clone()
    }

    pub fn bootstrap_report(&self) -> Option<&BootstrapReport> {
        self.bootstrap.as_ref()
    }

    pub fn startup_error(&self) -> Option<&str> {
        self.startup_error.as_deref()
    }

    pub fn render(&self) -> Result<UiNode, ApplicationError> {
        let state = self.store.snapshot()?;
        self.composition.render(&state).map_err(Into::into)
    }

    pub fn event_sink(&self) -> Arc<dyn UiEventSink> {
        self.composition
            .event_sink(self.dispatcher(), Arc::clone(&self.store))
    }

    pub fn live_tree_source(&self) -> Arc<dyn UiTreeSource> {
        self.composition.live_source(Arc::clone(&self.store))
    }

    pub fn pending_effect_count(&self) -> Result<usize, StoreError> {
        Ok(self.store.snapshot()?.pending_actions.len())
    }

    pub fn persist_session(&self, session: DesktopSession) -> Result<(), ApplicationError> {
        self.effects.persist_session(session)?;
        Ok(())
    }
}

impl Drop for DesktopApplication {
    fn drop(&mut self) {
        self.effects.streams().stop();
    }
}

fn build_runtime() -> Result<Runtime, ApplicationError> {
    Builder::new_multi_thread()
        .thread_name("punty-desktop-io")
        .worker_threads(2)
        .enable_all()
        .build()
        .map_err(ApplicationError::Runtime)
}

#[derive(Debug, Error)]
pub enum ApplicationError {
    #[error("could not initialize the desktop async runtime: {0}")]
    Runtime(std::io::Error),
    #[error(transparent)]
    Effect(#[from] EffectError),
    #[error(transparent)]
    Composition(#[from] CompositionError),
    #[error(transparent)]
    Store(#[from] StoreError),
    #[error(transparent)]
    Persistence(#[from] crate::PersistenceError),
}

#[cfg(test)]
mod tests {
    use desktop_api::{MockFixture, MockPuntyApi};

    use super::*;
    use crate::{LayoutRequest, load_layout};

    #[test]
    fn deterministic_mock_uses_the_production_composition() {
        let api = Arc::new(MockPuntyApi::new(MockFixture::minimal()));
        let app = DesktopApplication::bootstrap(
            api,
            load_layout(LayoutRequest::ShippedFocus, None).expect("layout"),
            None,
            DesktopSession::default(),
        )
        .expect("application");
        let report = app.bootstrap_report().expect("bootstrap report");
        assert_eq!(report.auth.token_source, "disabled");
        assert!(report.selected_workspace_id.is_none());
        app.render().expect("render").validate().expect("valid UI");
    }
}
