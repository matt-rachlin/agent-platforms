use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};

use thiserror::Error;

/// Application-owned boundary for explicit native file selections. The backend remains the
/// authority for workspace/artifact bytes; this service only reads or writes the exact local path
/// selected by the operator (or supplied by a deterministic platform adapter in tests).
pub trait DesktopFileTransfers: Send + Sync {
    fn read_source(&self, path: &str) -> Result<Vec<u8>, FileTransferError>;

    fn write_destination(
        &self,
        path: &str,
        content: &[u8],
        overwrite: bool,
    ) -> Result<(), FileTransferError>;
}

#[derive(Debug, Error)]
pub enum FileTransferError {
    #[error("local transfer path must be an explicit absolute path: {0}")]
    InvalidPath(String),
    #[error("local transfer failed for {path}: {source}")]
    Io {
        path: String,
        #[source]
        source: std::io::Error,
    },
}

#[derive(Clone, Copy, Debug, Default)]
pub struct FilesystemFileTransfers;

impl FilesystemFileTransfers {
    fn absolute_path(path: &str) -> Result<PathBuf, FileTransferError> {
        let value = Path::new(path);
        if path.trim().is_empty() || !value.is_absolute() {
            return Err(FileTransferError::InvalidPath(path.to_owned()));
        }
        Ok(value.to_path_buf())
    }
}

impl DesktopFileTransfers for FilesystemFileTransfers {
    fn read_source(&self, path: &str) -> Result<Vec<u8>, FileTransferError> {
        let resolved = Self::absolute_path(path)?;
        std::fs::read(&resolved).map_err(|source| FileTransferError::Io {
            path: path.to_owned(),
            source,
        })
    }

    fn write_destination(
        &self,
        path: &str,
        content: &[u8],
        overwrite: bool,
    ) -> Result<(), FileTransferError> {
        let resolved = Self::absolute_path(path)?;
        let mut options = OpenOptions::new();
        options.write(true);
        if overwrite {
            options.create(true).truncate(true);
        } else {
            options.create_new(true);
        }
        let mut file = options
            .open(&resolved)
            .map_err(|source| FileTransferError::Io {
                path: path.to_owned(),
                source,
            })?;
        file.write_all(content)
            .and_then(|()| file.flush())
            .map_err(|source| FileTransferError::Io {
                path: path.to_owned(),
                source,
            })
    }
}

#[cfg(test)]
mod tests {
    use std::fs;

    use super::*;

    #[test]
    fn filesystem_transfers_require_explicit_absolute_paths_and_honor_overwrite() {
        let transfers = FilesystemFileTransfers;
        assert!(matches!(
            transfers.write_destination("relative.bin", b"first", false),
            Err(FileTransferError::InvalidPath(_))
        ));

        let directory = tempfile::tempdir().expect("temp directory");
        let destination = directory.path().join("payload.bin");
        let path = destination.to_string_lossy();
        transfers
            .write_destination(&path, b"first", false)
            .expect("first write");
        assert!(
            transfers
                .write_destination(&path, b"second", false)
                .is_err()
        );
        transfers
            .write_destination(&path, b"second", true)
            .expect("overwrite");
        assert_eq!(fs::read(destination).expect("read result"), b"second");
    }
}
