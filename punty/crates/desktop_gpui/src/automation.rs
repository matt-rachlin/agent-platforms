//! Screenshot-mode-only stable-ID automation transport.
//!
//! The application adapter enables this Unix socket only when both the socket
//! environment variable and explicit screenshot mode are present. Normal and
//! live production launches therefore expose no automation endpoint.

use std::{
    env, fs,
    io::{BufRead, BufReader, Read, Write},
    os::unix::{
        fs::PermissionsExt,
        net::{UnixListener, UnixStream},
    },
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::{SyncSender, sync_channel},
    },
    thread::{self, JoinHandle},
    time::Duration,
};

use desktop_components::{
    MAX_UI_INTERACTION_TEXT_BYTES, UiInteractionRequest, UiInteractionResponse,
};
use futures::channel::mpsc;

pub const UI_AUTOMATION_SOCKET_ENV: &str = "PUNTY_UI_AUTOMATION_SOCKET";
const SCREENSHOT_MODE_ENV: &str = "PUNTY_SCREENSHOT_MODE";
const MAX_COMMAND_BYTES: usize = MAX_UI_INTERACTION_TEXT_BYTES + 64 * 1024;
const CLIENT_TIMEOUT: Duration = Duration::from_secs(15);

pub(crate) struct AutomationEnvelope {
    pub request: UiInteractionRequest,
    response: SyncSender<UiInteractionResponse>,
}

impl AutomationEnvelope {
    pub fn respond(self, response: UiInteractionResponse) {
        let _ = self.response.send(response);
    }
}

pub(crate) struct AutomationServer {
    socket_path: PathBuf,
    running: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

impl AutomationServer {
    pub fn start_from_environment() -> Result<
        (
            Option<Self>,
            Option<mpsc::UnboundedReceiver<AutomationEnvelope>>,
        ),
        String,
    > {
        let Some(socket_path) = env::var_os(UI_AUTOMATION_SOCKET_ENV).map(PathBuf::from) else {
            return Ok((None, None));
        };
        if env::var(SCREENSHOT_MODE_ENV).as_deref() != Ok("1") {
            return Err(format!(
                "{UI_AUTOMATION_SOCKET_ENV} requires {SCREENSHOT_MODE_ENV}=1"
            ));
        }
        if !socket_path.is_absolute() {
            return Err(format!("{UI_AUTOMATION_SOCKET_ENV} must be absolute"));
        }
        let parent = socket_path
            .parent()
            .filter(|parent| parent.is_dir())
            .ok_or_else(|| "automation socket parent must exist".to_owned())?;
        if fs::symlink_metadata(&socket_path).is_ok() {
            return Err("automation socket path already exists".into());
        }
        if fs::symlink_metadata(parent)
            .map_err(|error| format!("automation socket parent is unavailable: {error}"))?
            .file_type()
            .is_symlink()
        {
            return Err("automation socket parent cannot be a symlink".into());
        }

        let listener = UnixListener::bind(&socket_path)
            .map_err(|error| format!("failed to bind automation socket: {error}"))?;
        fs::set_permissions(&socket_path, fs::Permissions::from_mode(0o600))
            .map_err(|error| format!("failed to protect automation socket: {error}"))?;
        listener
            .set_nonblocking(true)
            .map_err(|error| format!("failed to configure automation socket: {error}"))?;

        let (sender, receiver) = mpsc::unbounded();
        let running = Arc::new(AtomicBool::new(true));
        let thread_running = Arc::clone(&running);
        let thread = thread::Builder::new()
            .name("desktop-ui-automation".into())
            .spawn(move || serve(listener, sender, &thread_running))
            .map_err(|error| format!("failed to start automation transport: {error}"))?;
        Ok((
            Some(Self {
                socket_path,
                running,
                thread: Some(thread),
            }),
            Some(receiver),
        ))
    }
}

impl Drop for AutomationServer {
    fn drop(&mut self) {
        self.running.store(false, Ordering::Release);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
        if fs::symlink_metadata(&self.socket_path)
            .is_ok_and(|metadata| std::os::unix::fs::FileTypeExt::is_socket(&metadata.file_type()))
        {
            let _ = fs::remove_file(&self.socket_path);
        }
    }
}

fn serve(
    listener: UnixListener,
    sender: mpsc::UnboundedSender<AutomationEnvelope>,
    running: &AtomicBool,
) {
    while running.load(Ordering::Acquire) {
        match listener.accept() {
            Ok((stream, _)) => handle_client(stream, &sender),
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(10));
            }
            Err(_) => break,
        }
    }
}

fn handle_client(mut stream: UnixStream, sender: &mpsc::UnboundedSender<AutomationEnvelope>) {
    let _ = stream.set_read_timeout(Some(CLIENT_TIMEOUT));
    let _ = stream.set_write_timeout(Some(CLIENT_TIMEOUT));
    let response = match read_request(&stream) {
        Ok(request) => dispatch_request(request, sender),
        Err(error) => UiInteractionResponse::failure(error.sequence, 0, error.message),
    };
    if let Ok(encoded) = response.to_json_line() {
        let _ = stream.write_all(&encoded);
        let _ = stream.flush();
    }
}

fn dispatch_request(
    request: UiInteractionRequest,
    sender: &mpsc::UnboundedSender<AutomationEnvelope>,
) -> UiInteractionResponse {
    let sequence = request.sequence;
    if let Err(error) = request.validate() {
        return UiInteractionResponse::failure(sequence, 0, error.to_string());
    }
    let (response_sender, response_receiver) = sync_channel(1);
    if sender
        .unbounded_send(AutomationEnvelope {
            request,
            response: response_sender,
        })
        .is_err()
    {
        return UiInteractionResponse::failure(sequence, 0, "native UI is no longer available");
    }
    response_receiver
        .recv_timeout(CLIENT_TIMEOUT)
        .unwrap_or_else(|_| {
            UiInteractionResponse::failure(sequence, 0, "native UI interaction timed out")
        })
}

#[derive(Debug)]
struct AutomationReadError {
    sequence: u64,
    message: String,
}

fn read_request(stream: &UnixStream) -> Result<UiInteractionRequest, AutomationReadError> {
    read_request_from(stream)
}

fn read_request_from(reader: impl Read) -> Result<UiInteractionRequest, AutomationReadError> {
    let mut line = String::new();
    let mut reader = BufReader::new(reader);
    let bytes = reader
        .by_ref()
        .take((MAX_COMMAND_BYTES + 1) as u64)
        .read_line(&mut line)
        .map_err(|error| AutomationReadError {
            sequence: 0,
            message: format!("failed to read interaction: {error}"),
        })?;
    if bytes == 0 || bytes > MAX_COMMAND_BYTES || !line.ends_with('\n') {
        return Err(AutomationReadError {
            sequence: 0,
            message: "interaction must be one bounded newline-delimited JSON object".into(),
        });
    }
    UiInteractionRequest::from_json_slice(line.trim_end().as_bytes()).map_err(|message| {
        AutomationReadError {
            sequence: 0,
            message,
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use desktop_components::{UiId, UiInteraction};
    use std::io::Cursor;

    #[test]
    fn newline_protocol_rejects_partial_and_accepts_versioned_json() {
        let encoded = UiInteractionRequest::new(
            4,
            UiInteraction::Click {
                target: UiId::from("tasks.open"),
            },
        )
        .to_json_line()
        .unwrap();
        let parsed = read_request_from(Cursor::new(encoded)).unwrap();
        assert_eq!(parsed.sequence, 4);

        assert!(read_request_from(Cursor::new(b"{}".as_slice())).is_err());
    }
}
