mod cli;
#[cfg(feature = "fixtures")]
mod fixture;

#[cfg(feature = "fixtures")]
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::{Arc, Mutex, Weak};
use std::thread::JoinHandle;

use cli::{CliRequest, DesktopCli};
use desktop_api::{MockFixture, MockPuntyApi, PuntyApi};
use desktop_app::{
    DesktopApplication, DesktopPersistence, DesktopSession, LayoutRequest, load_layout,
    persist_layout,
};
use desktop_components::{UiFrameObserver, UiFramePresented};
use desktop_gpui::{DesktopWindowAdapter, WindowOrigin, WindowSpec};
use desktop_theme::{IconRegistry, ThemeTokens};
use thiserror::Error;

fn main() {
    match DesktopCli::parse_environment().and_then(|request| match request {
        CliRequest::Help => {
            print!("{}", cli::HELP);
            Ok(())
        }
        CliRequest::Version => {
            println!("punty-desktop {}", env!("CARGO_PKG_VERSION"));
            Ok(())
        }
        CliRequest::Run(cli) => run(cli).map_err(|error| cli::CliError::Runtime(error.to_string())),
    }) {
        Ok(()) => {}
        Err(error) => {
            eprintln!("punty-desktop: {error}");
            std::process::exit(2);
        }
    }
}

fn run(cli: DesktopCli) -> Result<(), MainError> {
    let fixture_mode = cli.fixture.is_some();
    let persistence = (!fixture_mode)
        .then(DesktopPersistence::discover)
        .transpose()?
        .map(Arc::new);
    let mut preferences = persistence
        .as_ref()
        .map(|value| value.load_preferences())
        .transpose()?
        .unwrap_or_default();
    let session = persistence
        .as_ref()
        .map(|value| value.load_session())
        .transpose()?
        .unwrap_or_default();
    if let Some(endpoint) = &cli.endpoint {
        preferences.endpoint = endpoint.clone();
    }
    if preferences.theme_id != "red-pencil-light" {
        eprintln!(
            "punty-desktop: theme {:?} is unavailable; using red-pencil-light",
            preferences.theme_id
        );
        preferences.theme_id = "red-pencil-light".into();
    }
    let layout_request = cli
        .layout
        .as_deref()
        .map(LayoutRequest::parse)
        .unwrap_or_else(|| LayoutRequest::parse(&preferences.layout_id));
    let layout = match load_layout(layout_request, persistence.as_deref()) {
        Ok(layout) => layout,
        Err(error) if cli.layout.is_none() => {
            eprintln!(
                "punty-desktop: stored layout could not be restored ({error}); using {0}",
                desktop_app::DEFAULT_LAYOUT_ID
            );
            load_layout(LayoutRequest::ShippedDefault, None)?
        }
        Err(error) => return Err(error.into()),
    };
    preferences.layout_id = layout.id.clone();
    if let Some(persistence) = persistence.as_ref() {
        persist_layout(&layout, persistence)?;
        persistence.save_preferences(&preferences)?;
    }

    let api: Arc<dyn PuntyApi> = if cli.mock {
        Arc::new(MockPuntyApi::new(MockFixture::operable()))
    } else {
        desktop_app::http_api(&preferences.endpoint, &cli.token_environment_variable)?
    };

    let app = Arc::new(application(
        api,
        layout,
        persistence.clone(),
        session.clone(),
        &cli,
    )?);
    if let Some(error) = app.startup_error() {
        eprintln!("punty-desktop: backend is unavailable: {error}");
    }
    let source = app.live_tree_source();
    let sink = app.event_sink();
    let (width, height) = if fixture_mode {
        (cli.screenshot_width, cli.screenshot_height)
    } else {
        (session.window.width, session.window.height)
    };
    let mut spec = WindowSpec::new("Punty", "dev.punty.Desktop");
    spec.width = width;
    spec.height = height;
    if !fixture_mode {
        spec.maximized = session.window.maximized;
        spec.origin = session
            .window
            .origin_x_px
            .zip(session.window.origin_y_px)
            .map(|(x_px, y_px)| WindowOrigin { x_px, y_px });
    }

    let readiness = start_readiness_writer(&cli, Arc::downgrade(&app))?;
    let observer = Arc::new(ApplicationFrameObserver::new(readiness.sender.clone()));
    let adapter_result = DesktopWindowAdapter::new(
        ThemeTokens::red_pencil_light(),
        IconRegistry::instrument_panel(),
    )
    .run_live(spec, source, sink, observer.clone());
    let last_frame = observer.latest_frame();
    drop(observer);
    readiness.finish()?;
    adapter_result?;

    if !fixture_mode {
        let mut restored = session;
        if let Some(frame) = last_frame {
            restored.window.maximized = frame.window.maximized;
            if !frame.window.maximized && !frame.window.fullscreen {
                restored.window.width = frame.window.width_px.clamp(320, 16_384) as u16;
                restored.window.height = frame.window.height_px.clamp(240, 16_384) as u16;
                restored.window.origin_x_px = Some(frame.window.x_px);
                restored.window.origin_y_px = Some(frame.window.y_px);
            }
        }
        app.persist_session(restored)?;
    }
    Ok(())
}

fn application(
    api: Arc<dyn PuntyApi>,
    layout: desktop_shell::LayoutDocument,
    persistence: Option<Arc<DesktopPersistence>>,
    session: DesktopSession,
    cli: &DesktopCli,
) -> Result<DesktopApplication, MainError> {
    if let Some(name) = cli.fixture.as_deref() {
        #[cfg(feature = "fixtures")]
        {
            use desktop_testing::{DeterministicFixtureProvider, FixtureProvider};
            let scenario = name.parse()?;
            let fixture = DeterministicFixtureProvider.load(scenario)?;
            return Ok(DesktopApplication::seeded(
                api,
                layout,
                fixture::project_fixture(&fixture),
                None,
            )?);
        }
        #[cfg(not(feature = "fixtures"))]
        {
            let _ = (api, layout, persistence, session);
            return Err(MainError::FixturesUnavailable(name.to_owned()));
        }
    }
    Ok(DesktopApplication::bootstrap(
        api,
        layout,
        persistence,
        session,
    )?)
}

struct ApplicationFrameObserver {
    latest: Mutex<Option<UiFramePresented>>,
    readiness: Option<mpsc::Sender<UiFramePresented>>,
}

impl ApplicationFrameObserver {
    fn new(readiness: Option<mpsc::Sender<UiFramePresented>>) -> Self {
        Self {
            latest: Mutex::new(None),
            readiness,
        }
    }

    fn latest_frame(&self) -> Option<UiFramePresented> {
        self.latest.lock().ok().and_then(|frame| *frame)
    }
}

impl UiFrameObserver for ApplicationFrameObserver {
    fn frame_presented(&self, frame: UiFramePresented) {
        if let Ok(mut latest) = self.latest.try_lock() {
            *latest = Some(frame);
        }
        if let Some(readiness) = self.readiness.as_ref() {
            // `std::sync::mpsc::Sender` is unbounded: this never waits for filesystem work.
            let _ = readiness.send(frame);
        }
    }
}

struct ReadinessWorker {
    sender: Option<mpsc::Sender<UiFramePresented>>,
    handle: Option<JoinHandle<()>>,
    error: Arc<Mutex<Option<String>>>,
}

impl ReadinessWorker {
    fn disabled() -> Self {
        Self {
            sender: None,
            handle: None,
            error: Arc::new(Mutex::new(None)),
        }
    }

    fn finish(mut self) -> Result<(), MainError> {
        self.sender.take();
        if let Some(handle) = self.handle.take()
            && handle.join().is_err()
        {
            return Err(MainError::Readiness(
                "readiness writer thread panicked".into(),
            ));
        }
        if let Some(error) = self.error.lock().ok().and_then(|mut error| error.take()) {
            return Err(MainError::Readiness(error));
        }
        Ok(())
    }
}

#[cfg(feature = "fixtures")]
fn start_readiness_writer(
    cli: &DesktopCli,
    application: Weak<DesktopApplication>,
) -> Result<ReadinessWorker, MainError> {
    use std::fs;

    use desktop_testing::{FixtureScenario, FixtureViewport};

    let Some(path) = cli.screenshot_ready_file.as_deref() else {
        return Ok(ReadinessWorker::disabled());
    };
    let scenario: FixtureScenario = cli
        .fixture
        .as_deref()
        .ok_or_else(|| MainError::Readiness("missing fixture scenario".into()))?
        .parse()?;
    let viewport = FixtureViewport::new(
        u32::from(cli.screenshot_width),
        u32::from(cli.screenshot_height),
        u32::from(cli.screenshot_scale_milli),
    );
    let parent = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .ok_or_else(|| MainError::Readiness("readiness path must have a parent".into()))?;
    fs::create_dir_all(parent).map_err(|source| MainError::ReadinessIo {
        path: parent.to_owned(),
        source,
    })?;
    if fs::symlink_metadata(path).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
        return Err(MainError::Readiness(
            "refusing symlink readiness target".into(),
        ));
    }

    let path = path.to_owned();
    let (sender, receiver) = mpsc::channel::<UiFramePresented>();
    let error = Arc::new(Mutex::new(None));
    let error_slot = Arc::clone(&error);
    let handle = std::thread::Builder::new()
        .name("desktop-screenshot-readiness".into())
        .spawn(move || {
            while let Ok(frame) = receiver.recv() {
                let Some(application) = application.upgrade() else {
                    record_readiness_error(
                        &error_slot,
                        "desktop application closed before readiness",
                    );
                    return;
                };
                match application.pending_effect_count() {
                    Ok(0) => {
                        if let Err(error) =
                            write_fixture_readiness(&path, scenario, viewport, frame.frame_sequence)
                        {
                            record_readiness_error(&error_slot, &error.to_string());
                            eprintln!("punty-desktop: {error}");
                        }
                        return;
                    }
                    Ok(_) => {}
                    Err(error) => {
                        record_readiness_error(&error_slot, &error.to_string());
                        return;
                    }
                }
            }
            record_readiness_error(
                &error_slot,
                "window closed before a settled frame was presented",
            );
        })
        .map_err(MainError::ReadinessThread)?;
    Ok(ReadinessWorker {
        sender: Some(sender),
        handle: Some(handle),
        error,
    })
}

#[cfg(not(feature = "fixtures"))]
fn start_readiness_writer(
    cli: &DesktopCli,
    _application: Weak<DesktopApplication>,
) -> Result<ReadinessWorker, MainError> {
    if cli.screenshot_ready_file.is_some() {
        return Err(MainError::FixturesUnavailable(
            cli.fixture.clone().unwrap_or_default(),
        ));
    }
    Ok(ReadinessWorker::disabled())
}

#[cfg(feature = "fixtures")]
fn record_readiness_error(slot: &Mutex<Option<String>>, message: &str) {
    if let Ok(mut slot) = slot.lock() {
        *slot = Some(message.to_owned());
    }
}

#[cfg(feature = "fixtures")]
fn write_fixture_readiness(
    path: &Path,
    scenario: desktop_testing::FixtureScenario,
    viewport: desktop_testing::FixtureViewport,
    frame_sequence: u64,
) -> Result<(), MainError> {
    use std::fs::{self, OpenOptions};
    use std::io::Write;

    use desktop_testing::ScreenshotReadiness;

    let readiness = ScreenshotReadiness::ready(scenario, viewport, frame_sequence);
    let parent = path
        .parent()
        .filter(|parent| !parent.as_os_str().is_empty())
        .ok_or_else(|| MainError::Readiness("readiness path must have a parent".into()))?;
    let temporary = path.with_extension(format!("ready.tmp-{}", std::process::id()));
    if fs::symlink_metadata(&temporary).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
        return Err(MainError::Readiness(
            "refusing symlink readiness temporary target".into(),
        ));
    }
    let bytes = serde_json::to_vec_pretty(&readiness)?;
    let mut options = OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(&temporary)
        .map_err(|source| MainError::ReadinessIo {
            path: temporary.clone(),
            source,
        })?;
    file.write_all(&bytes)
        .and_then(|()| file.sync_all())
        .map_err(|source| MainError::ReadinessIo {
            path: temporary.clone(),
            source,
        })?;
    fs::rename(&temporary, path).map_err(|source| MainError::ReadinessIo {
        path: path.to_owned(),
        source,
    })?;
    fs::File::open(parent)
        .and_then(|directory| directory.sync_all())
        .map_err(|source| MainError::ReadinessIo {
            path: parent.to_owned(),
            source,
        })?;
    Ok(())
}

#[derive(Debug, Error)]
enum MainError {
    #[error(transparent)]
    Persistence(#[from] desktop_app::PersistenceError),
    #[error(transparent)]
    Composition(#[from] desktop_app::CompositionError),
    #[error(transparent)]
    Api(#[from] desktop_api::ApiError),
    #[error(transparent)]
    Application(#[from] desktop_app::ApplicationError),
    #[error(transparent)]
    Adapter(#[from] desktop_gpui::AdapterError),
    #[cfg(feature = "fixtures")]
    #[error(transparent)]
    Fixture(#[from] desktop_testing::FixtureError),
    #[cfg(not(feature = "fixtures"))]
    #[error("fixture {0:?} requires rebuilding with `--features fixtures`")]
    FixturesUnavailable(String),
    #[error("screenshot readiness failed: {0}")]
    Readiness(String),
    #[cfg(feature = "fixtures")]
    #[error("could not start screenshot readiness writer: {0}")]
    ReadinessThread(std::io::Error),
    #[cfg(feature = "fixtures")]
    #[error("screenshot readiness I/O failed at {path}: {source}")]
    ReadinessIo {
        path: PathBuf,
        source: std::io::Error,
    },
    #[cfg(feature = "fixtures")]
    #[error(transparent)]
    Json(#[from] serde_json::Error),
}

#[cfg(test)]
mod tests {
    use desktop_components::UiWindowState;

    use super::*;

    fn presented_frame() -> UiFramePresented {
        UiFramePresented {
            frame_sequence: 3,
            tree_revision: 7,
            first_presented: true,
            viewport_width_px: 1_920,
            viewport_height_px: 1_080,
            window: UiWindowState {
                x_px: 40,
                y_px: 30,
                width_px: 1_440,
                height_px: 960,
                maximized: false,
                fullscreen: false,
            },
        }
    }

    #[test]
    fn frame_observer_records_and_forwards_without_blocking_io() {
        let (sender, receiver) = mpsc::channel();
        let observer = ApplicationFrameObserver::new(Some(sender));
        let frame = presented_frame();
        observer.frame_presented(frame);
        assert_eq!(observer.latest_frame(), Some(frame));
        assert_eq!(receiver.try_recv().expect("forwarded frame"), frame);
    }

    #[cfg(not(feature = "fixtures"))]
    #[test]
    fn named_fixture_is_explicitly_unavailable_in_production_graph() {
        let cli = DesktopCli {
            mock: true,
            fixture: Some("full-workbench".into()),
            ..DesktopCli::default()
        };
        let api: Arc<dyn PuntyApi> = Arc::new(MockPuntyApi::new(MockFixture::minimal()));
        let result = application(
            api,
            load_layout(LayoutRequest::ShippedDefault, None).expect("layout"),
            None,
            DesktopSession::default(),
            &cli,
        );
        let Err(error) = result else {
            panic!("fixture feature should be required");
        };
        assert!(matches!(error, MainError::FixturesUnavailable(name) if name == "full-workbench"));
    }

    #[cfg(feature = "fixtures")]
    #[test]
    fn readiness_document_uses_presented_frame_sequence() {
        use desktop_testing::{FixtureScenario, FixtureViewport, ScreenshotReadiness};

        let directory = tempfile::tempdir().expect("tempdir");
        let path = directory.path().join("ready.json");
        let viewport = FixtureViewport::new(1_920, 1_080, 1_000);
        write_fixture_readiness(&path, FixtureScenario::FullWorkbench, viewport, 3)
            .expect("write readiness");
        let value: ScreenshotReadiness =
            serde_json::from_slice(&std::fs::read(&path).expect("readiness bytes"))
                .expect("readiness JSON");
        value
            .validate_for_capture(FixtureScenario::FullWorkbench, viewport)
            .expect("valid capture contract");
        assert_eq!(value.frame, 3);
        assert_eq!(
            std::fs::read_dir(directory.path())
                .expect("read directory")
                .count(),
            1
        );
    }
}
