use std::collections::BTreeMap;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use desktop_state::{DesktopReadModel, OpenResource};
use serde::{Deserialize, Serialize};
use thiserror::Error;

const APPLICATION_DIRECTORY: &str = "punty";
const CONFIG_FILE: &str = "desktop.json";
const SESSION_FILE: &str = "session.json";
const PERSISTENCE_SCHEMA_VERSION: u16 = 1;
static TEMPORARY_SEQUENCE: AtomicU64 = AtomicU64::new(1);

/// Non-secret operator preferences stored below `$XDG_CONFIG_HOME`.
///
/// Authentication material is intentionally not representable by this type.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct DesktopPreferences {
    pub schema_version: u16,
    pub endpoint: String,
    pub theme_id: String,
    pub layout_id: String,
    pub density_id: String,
    pub notifications_enabled: bool,
    pub log_level: String,
}

impl Default for DesktopPreferences {
    fn default() -> Self {
        Self {
            schema_version: PERSISTENCE_SCHEMA_VERSION,
            endpoint: "http://127.0.0.1:8000".to_owned(),
            theme_id: "plum-charcoal".to_owned(),
            layout_id: "default-workbench".to_owned(),
            density_id: "compact".to_owned(),
            notifications_enabled: true,
            log_level: "info".to_owned(),
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct WindowPlacement {
    pub width: u16,
    pub height: u16,
    pub origin_x_px: Option<i32>,
    pub origin_y_px: Option<i32>,
    pub maximized: bool,
}

impl Default for WindowPlacement {
    fn default() -> Self {
        Self {
            width: 1_440,
            height: 960,
            origin_x_px: None,
            origin_y_px: None,
            maximized: false,
        }
    }
}

impl WindowPlacement {
    pub fn normalized(mut self) -> Self {
        self.width = self.width.clamp(320, 16_384);
        self.height = self.height.clamp(240, 16_384);
        match (self.origin_x_px, self.origin_y_px) {
            (Some(x), Some(y)) => {
                self.origin_x_px = Some(x.clamp(-1_000_000, 1_000_000));
                self.origin_y_px = Some(y.clamp(-1_000_000, 1_000_000));
            }
            _ => {
                self.origin_x_px = None;
                self.origin_y_px = None;
            }
        }
        self
    }
}

#[derive(Clone, Debug, Default, Eq, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct SelectionState {
    pub workspace_id: Option<String>,
    pub run_id: Option<String>,
    pub active_agent_by_run: BTreeMap<String, String>,
    pub config_page_id: Option<String>,
    pub open_file: Option<OpenFileSelection>,
    pub open_artifact_id: Option<String>,
}

impl SelectionState {
    pub fn from_model(model: &DesktopReadModel) -> Self {
        let (open_file, open_artifact_id) = match &model.open_resource {
            Some(OpenResource::File { workspace_id, path }) => (
                Some(OpenFileSelection {
                    workspace_id: workspace_id.to_string(),
                    path: path.clone(),
                }),
                None,
            ),
            Some(OpenResource::Artifact(artifact_id)) => (None, Some(artifact_id.to_string())),
            None => (None, None),
        };
        Self {
            workspace_id: model
                .selected_workspace_id
                .as_ref()
                .map(ToString::to_string),
            run_id: model.selected_run_id.as_ref().map(ToString::to_string),
            active_agent_by_run: model
                .active_agent_by_run
                .iter()
                .map(|(run, agent)| (run.to_string(), agent.to_string()))
                .collect(),
            config_page_id: Some(model.active_config_page.to_string()),
            open_file,
            open_artifact_id,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OpenFileSelection {
    pub workspace_id: String,
    pub path: String,
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct DesktopSession {
    pub schema_version: u16,
    pub window: WindowPlacement,
    pub selection: SelectionState,
}

impl Default for DesktopSession {
    fn default() -> Self {
        Self {
            schema_version: PERSISTENCE_SCHEMA_VERSION,
            window: WindowPlacement::default(),
            selection: SelectionState::default(),
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct XdgPaths {
    pub config_directory: PathBuf,
    pub state_directory: PathBuf,
}

impl XdgPaths {
    pub fn discover() -> Result<Self, PersistenceError> {
        Self::from_environment(|name| env::var_os(name))
    }

    fn from_environment(
        mut read: impl FnMut(&str) -> Option<std::ffi::OsString>,
    ) -> Result<Self, PersistenceError> {
        let home = read("HOME").map(PathBuf::from);
        let config_root = read("XDG_CONFIG_HOME")
            .map(PathBuf::from)
            .or_else(|| home.as_ref().map(|value| value.join(".config")))
            .ok_or(PersistenceError::MissingHome("XDG_CONFIG_HOME"))?;
        let state_root = read("XDG_STATE_HOME")
            .map(PathBuf::from)
            .or_else(|| home.as_ref().map(|value| value.join(".local/state")))
            .ok_or(PersistenceError::MissingHome("XDG_STATE_HOME"))?;
        if !config_root.is_absolute() || !state_root.is_absolute() {
            return Err(PersistenceError::RelativeXdgPath);
        }
        Ok(Self {
            config_directory: config_root.join(APPLICATION_DIRECTORY),
            state_directory: state_root.join(APPLICATION_DIRECTORY),
        })
    }
}

#[derive(Clone, Debug)]
pub struct DesktopPersistence {
    paths: XdgPaths,
}

impl DesktopPersistence {
    pub fn discover() -> Result<Self, PersistenceError> {
        Ok(Self::new(XdgPaths::discover()?))
    }

    pub fn new(paths: XdgPaths) -> Self {
        Self { paths }
    }

    pub fn paths(&self) -> &XdgPaths {
        &self.paths
    }

    pub fn layout_directory(&self) -> PathBuf {
        self.paths.state_directory.join("layouts")
    }

    pub fn prepare_layout_directory(&self) -> Result<PathBuf, PersistenceError> {
        let directory = self.layout_directory();
        fs::create_dir_all(&directory).map_err(|source| PersistenceError::Io {
            path: directory.clone(),
            source,
        })?;
        set_private_directory_permissions(&self.paths.state_directory)?;
        set_private_directory_permissions(&directory)?;
        Ok(directory)
    }

    pub fn load_preferences(&self) -> Result<DesktopPreferences, PersistenceError> {
        let value = read_json_or_default(&self.paths.config_directory.join(CONFIG_FILE))?;
        validate_preferences(&value)?;
        Ok(value)
    }

    pub fn save_preferences(&self, value: &DesktopPreferences) -> Result<(), PersistenceError> {
        validate_preferences(value)?;
        write_json_atomic(&self.paths.config_directory.join(CONFIG_FILE), value)
    }

    pub fn load_session(&self) -> Result<DesktopSession, PersistenceError> {
        let mut value: DesktopSession =
            read_json_or_default(&self.paths.state_directory.join(SESSION_FILE))?;
        if value.schema_version != PERSISTENCE_SCHEMA_VERSION {
            return Err(PersistenceError::UnsupportedSchema(value.schema_version));
        }
        value.window = value.window.normalized();
        Ok(value)
    }

    pub fn save_session(&self, value: &DesktopSession) -> Result<(), PersistenceError> {
        let mut value = value.clone();
        value.schema_version = PERSISTENCE_SCHEMA_VERSION;
        value.window = value.window.normalized();
        write_json_atomic(&self.paths.state_directory.join(SESSION_FILE), &value)
    }
}

fn validate_preferences(value: &DesktopPreferences) -> Result<(), PersistenceError> {
    if value.schema_version != PERSISTENCE_SCHEMA_VERSION {
        return Err(PersistenceError::UnsupportedSchema(value.schema_version));
    }
    if value.endpoint.trim().is_empty()
        || value.theme_id.trim().is_empty()
        || value.layout_id.trim().is_empty()
        || value.density_id != "compact"
        || !matches!(
            value.log_level.as_str(),
            "error" | "warn" | "info" | "debug" | "trace"
        )
    {
        return Err(PersistenceError::InvalidPreferences);
    }
    let endpoint =
        reqwest::Url::parse(&value.endpoint).map_err(|_| PersistenceError::InvalidEndpoint)?;
    if !matches!(endpoint.scheme(), "http" | "https")
        || endpoint.cannot_be_a_base()
        || !endpoint.username().is_empty()
        || endpoint.password().is_some()
    {
        return Err(PersistenceError::InvalidEndpoint);
    }
    Ok(())
}

fn read_json_or_default<T>(path: &Path) -> Result<T, PersistenceError>
where
    T: serde::de::DeserializeOwned + Default,
{
    match fs::read(path) {
        Ok(bytes) => serde_json::from_slice(&bytes).map_err(|source| PersistenceError::Json {
            path: path.to_owned(),
            source,
        }),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(T::default()),
        Err(source) => Err(PersistenceError::Io {
            path: path.to_owned(),
            source,
        }),
    }
}

fn write_json_atomic<T: Serialize>(path: &Path, value: &T) -> Result<(), PersistenceError> {
    let parent = path
        .parent()
        .ok_or_else(|| PersistenceError::InvalidPath(path.to_owned()))?;
    fs::create_dir_all(parent).map_err(|source| PersistenceError::Io {
        path: parent.to_owned(),
        source,
    })?;
    set_private_directory_permissions(parent)?;
    if fs::symlink_metadata(path).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
        return Err(PersistenceError::SymlinkTarget(path.to_owned()));
    }
    let sequence = TEMPORARY_SEQUENCE.fetch_add(1, Ordering::Relaxed);
    let temporary = path.with_extension(format!("json.tmp-{}-{sequence}", std::process::id()));
    if fs::symlink_metadata(&temporary).is_ok_and(|metadata| metadata.file_type().is_symlink()) {
        return Err(PersistenceError::SymlinkTarget(temporary));
    }
    let bytes = serde_json::to_vec_pretty(value).map_err(|source| PersistenceError::Json {
        path: path.to_owned(),
        source,
    })?;
    let mut options = OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(&temporary)
        .map_err(|source| PersistenceError::Io {
            path: temporary.clone(),
            source,
        })?;
    file.write_all(&bytes)
        .and_then(|()| file.sync_all())
        .map_err(|source| PersistenceError::Io {
            path: temporary.clone(),
            source,
        })?;
    fs::rename(&temporary, path).map_err(|source| PersistenceError::Io {
        path: path.to_owned(),
        source,
    })?;
    fs::File::open(parent)
        .and_then(|directory| directory.sync_all())
        .map_err(|source| PersistenceError::Io {
            path: parent.to_owned(),
            source,
        })?;
    Ok(())
}

#[cfg(unix)]
fn set_private_directory_permissions(path: &Path) -> Result<(), PersistenceError> {
    use std::os::unix::fs::PermissionsExt;
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).map_err(|source| {
        PersistenceError::Io {
            path: path.to_owned(),
            source,
        }
    })
}

#[cfg(not(unix))]
fn set_private_directory_permissions(_path: &Path) -> Result<(), PersistenceError> {
    Ok(())
}

#[derive(Debug, Error)]
pub enum PersistenceError {
    #[error("neither {0} nor HOME identifies an XDG directory")]
    MissingHome(&'static str),
    #[error("XDG roots must be absolute paths")]
    RelativeXdgPath,
    #[error("unsupported desktop persistence schema version {0}")]
    UnsupportedSchema(u16),
    #[error("desktop preferences contain an empty endpoint, theme, or layout")]
    InvalidPreferences,
    #[error("desktop endpoint must be an HTTP(S) base URL without credentials")]
    InvalidEndpoint,
    #[error("persistence target is invalid: {0}")]
    InvalidPath(PathBuf),
    #[error("refusing to replace symlink persistence target: {0}")]
    SymlinkTarget(PathBuf),
    #[error("desktop persistence I/O failed at {path}: {source}")]
    Io { path: PathBuf, source: io::Error },
    #[error("desktop persistence JSON failed at {path}: {source}")]
    Json {
        path: PathBuf,
        source: serde_json::Error,
    },
}

#[cfg(test)]
mod tests {
    use super::*;

    fn repository() -> (tempfile::TempDir, DesktopPersistence) {
        let directory = tempfile::tempdir().expect("tempdir");
        let persistence = DesktopPersistence::new(XdgPaths {
            config_directory: directory.path().join("config"),
            state_directory: directory.path().join("state"),
        });
        (directory, persistence)
    }

    #[test]
    fn defaults_and_round_trip_never_gain_a_credential_field() {
        let (_directory, persistence) = repository();
        assert_eq!(
            persistence.load_preferences().expect("defaults"),
            DesktopPreferences::default()
        );
        let preferences = DesktopPreferences {
            endpoint: "https://harness.example.test".into(),
            ..DesktopPreferences::default()
        };
        persistence.save_preferences(&preferences).expect("save");
        persistence
            .save_preferences(&preferences)
            .expect("replace atomically");
        let raw = fs::read_to_string(persistence.paths().config_directory.join(CONFIG_FILE))
            .expect("read");
        assert!(!raw.contains("token"));
        assert!(!raw.contains("credential"));
        assert_eq!(persistence.load_preferences().expect("load"), preferences);
    }

    #[test]
    fn window_dimensions_are_restored_with_safe_bounds() {
        let (_directory, persistence) = repository();
        let session = DesktopSession {
            schema_version: PERSISTENCE_SCHEMA_VERSION,
            window: WindowPlacement {
                width: 1,
                height: u16::MAX,
                origin_x_px: Some(i32::MIN),
                origin_y_px: None,
                maximized: true,
            },
            selection: SelectionState::default(),
        };
        persistence.save_session(&session).expect("save");
        assert_eq!(
            persistence.load_session().expect("load").window,
            WindowPlacement {
                width: 320,
                height: 16_384,
                origin_x_px: None,
                origin_y_px: None,
                maximized: true,
            }
        );
    }

    #[test]
    fn paired_window_origin_is_bounded_and_round_tripped() {
        let (_directory, persistence) = repository();
        let session = DesktopSession {
            window: WindowPlacement {
                origin_x_px: Some(i32::MIN),
                origin_y_px: Some(i32::MAX),
                ..WindowPlacement::default()
            },
            ..DesktopSession::default()
        };
        persistence.save_session(&session).expect("save");
        let restored = persistence.load_session().expect("load");
        assert_eq!(restored.window.origin_x_px, Some(-1_000_000));
        assert_eq!(restored.window.origin_y_px, Some(1_000_000));
    }

    #[test]
    fn xdg_discovery_rejects_relative_roots() {
        let result = XdgPaths::from_environment(|name| match name {
            "HOME" => Some("/home/test".into()),
            "XDG_CONFIG_HOME" => Some("relative".into()),
            _ => None,
        });
        assert!(matches!(result, Err(PersistenceError::RelativeXdgPath)));
    }

    #[test]
    fn credential_bearing_endpoints_are_never_persisted() {
        let (_directory, persistence) = repository();
        let preferences = DesktopPreferences {
            endpoint: "https://operator:secret@example.test".into(),
            ..DesktopPreferences::default()
        };
        assert!(matches!(
            persistence.save_preferences(&preferences),
            Err(PersistenceError::InvalidEndpoint)
        ));
        assert!(
            !persistence
                .paths()
                .config_directory
                .join(CONFIG_FILE)
                .exists()
        );
    }
}
