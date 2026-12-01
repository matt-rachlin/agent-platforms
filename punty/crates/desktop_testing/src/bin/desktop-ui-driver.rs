use std::ffi::OsString;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
#[cfg(unix)]
use std::net::Shutdown;
#[cfg(unix)]
use std::os::unix::fs::FileTypeExt;
#[cfg(unix)]
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::time::Duration;

use desktop_components::{
    MAX_UI_INTERACTION_TEXT_BYTES, UiInteractionRequest, UiInteractionResponse,
};
use desktop_testing::validate_ui_interaction_response;

const MAX_RESPONSE_BYTES: u64 = 1024 * 1024;
const REQUEST_OVERHEAD_BYTES: u64 = 64 * 1024;

const USAGE: &str = "Usage: desktop-ui-driver --socket PATH --request JSON [--timeout-ms N]\n\
Send one versioned UiInteractionRequest JSON line to the screenshot-only desktop\n\
automation socket. A validated UiInteractionResponse is written to stdout.\n";

fn main() {
    let arguments: Vec<OsString> = std::env::args_os().collect();
    if arguments.len() == 2 && matches!(arguments[1].to_str(), Some("--help" | "-h")) {
        print!("{USAGE}");
        return;
    }
    if let Err(error) = run(arguments) {
        eprintln!("desktop-ui-driver: {error}");
        std::process::exit(1);
    }
}

fn run(arguments: impl IntoIterator<Item = OsString>) -> Result<(), String> {
    let cli = DriverCli::parse(arguments)?;
    let request = read_request(&cli.request)?;
    request
        .validate()
        .map_err(|error| format!("invalid interaction request: {error}"))?;
    let response = exchange(&cli, &request)?;
    validate_ui_interaction_response(&request, &response)
        .map_err(|error| format!("invalid interaction response: {error}"))?;
    serde_json::to_writer(std::io::stdout().lock(), &response)
        .map_err(|error| format!("could not write interaction response: {error}"))?;
    println!();
    Ok(())
}

#[derive(Clone, Debug, Eq, PartialEq)]
struct DriverCli {
    socket: PathBuf,
    request: PathBuf,
    timeout: Duration,
}

impl DriverCli {
    fn parse(arguments: impl IntoIterator<Item = OsString>) -> Result<Self, String> {
        let mut arguments = arguments.into_iter();
        let _program = arguments.next();
        let values: Vec<OsString> = arguments.collect();
        let mut socket = None;
        let mut request = None;
        let mut timeout_ms = 5_000_u64;
        let mut index = 0;
        while index < values.len() {
            let flag = values[index]
                .to_str()
                .ok_or_else(|| "arguments must be valid Unicode".to_owned())?;
            match flag {
                "--socket" => socket = Some(path_value(&values, &mut index, flag)?),
                "--request" => request = Some(path_value(&values, &mut index, flag)?),
                "--timeout-ms" => {
                    let value = string_value(&values, &mut index, flag)?;
                    timeout_ms = value
                        .parse::<u64>()
                        .map_err(|_| "--timeout-ms must be an integer".to_owned())?;
                    if !(100..=300_000).contains(&timeout_ms) {
                        return Err("--timeout-ms must be from 100 through 300000".to_owned());
                    }
                }
                "--help" | "-h" => return Err(USAGE.trim_end().to_owned()),
                _ => return Err(format!("unknown argument {flag}\n{USAGE}")),
            }
            index += 1;
        }
        Ok(Self {
            socket: socket.ok_or_else(|| format!("missing --socket\n{USAGE}"))?,
            request: request.ok_or_else(|| format!("missing --request\n{USAGE}"))?,
            timeout: Duration::from_millis(timeout_ms),
        })
    }
}

fn path_value(values: &[OsString], index: &mut usize, flag: &str) -> Result<PathBuf, String> {
    *index += 1;
    values
        .get(*index)
        .filter(|value| !value.is_empty())
        .map(PathBuf::from)
        .ok_or_else(|| format!("{flag} requires a path"))
}

fn string_value(values: &[OsString], index: &mut usize, flag: &str) -> Result<String, String> {
    *index += 1;
    values
        .get(*index)
        .and_then(|value| value.to_str())
        .filter(|value| !value.is_empty())
        .map(str::to_owned)
        .ok_or_else(|| format!("{flag} requires a value"))
}

fn read_request(path: &Path) -> Result<UiInteractionRequest, String> {
    let metadata = fs::symlink_metadata(path)
        .map_err(|error| format!("could not inspect request file: {error}"))?;
    if metadata.file_type().is_symlink() || !metadata.is_file() {
        return Err("request must be a regular file, not a symlink".to_owned());
    }
    let maximum = MAX_UI_INTERACTION_TEXT_BYTES as u64 + REQUEST_OVERHEAD_BYTES;
    if metadata.len() > maximum {
        return Err(format!(
            "interaction request is {} bytes; maximum is {maximum}",
            metadata.len()
        ));
    }
    let bytes = fs::read(path).map_err(|error| format!("could not read request: {error}"))?;
    serde_json::from_slice(&bytes)
        .map_err(|error| format!("request is not valid interaction JSON: {error}"))
}

#[cfg(unix)]
fn exchange(
    cli: &DriverCli,
    request: &UiInteractionRequest,
) -> Result<UiInteractionResponse, String> {
    if let Ok(metadata) = fs::symlink_metadata(&cli.socket)
        && !metadata.file_type().is_socket()
    {
        return Err("automation endpoint is not a Unix socket".to_owned());
    }
    let stream = UnixStream::connect(&cli.socket)
        .map_err(|error| format!("could not connect to automation socket: {error}"))?;
    stream
        .set_read_timeout(Some(cli.timeout))
        .and_then(|()| stream.set_write_timeout(Some(cli.timeout)))
        .map_err(|error| format!("could not configure automation socket timeout: {error}"))?;
    exchange_stream(stream, request)
}

#[cfg(unix)]
fn exchange_stream(
    mut stream: UnixStream,
    request: &UiInteractionRequest,
) -> Result<UiInteractionResponse, String> {
    serde_json::to_writer(&mut stream, request)
        .map_err(|error| format!("could not encode interaction request: {error}"))?;
    stream
        .write_all(b"\n")
        .and_then(|()| stream.flush())
        .map_err(|error| format!("could not send interaction request: {error}"))?;
    stream
        .shutdown(Shutdown::Write)
        .map_err(|error| format!("could not finish interaction request: {error}"))?;

    let mut response = Vec::new();
    let mut reader = BufReader::new(stream.take(MAX_RESPONSE_BYTES + 1));
    reader
        .read_until(b'\n', &mut response)
        .map_err(|error| format!("could not read interaction response: {error}"))?;
    if response.len() as u64 > MAX_RESPONSE_BYTES {
        return Err("interaction response exceeds one MiB".to_owned());
    }
    if response.last() != Some(&b'\n') {
        return Err("interaction response was not newline terminated".to_owned());
    }
    serde_json::from_slice(&response)
        .map_err(|error| format!("response is not valid interaction JSON: {error}"))
}

#[cfg(not(unix))]
fn exchange(
    _cli: &DriverCli,
    _request: &UiInteractionRequest,
) -> Result<UiInteractionResponse, String> {
    Err("desktop UI automation requires Unix domain sockets".to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_required_paths_and_bounded_timeout() {
        let parsed = DriverCli::parse([
            OsString::from("driver"),
            OsString::from("--socket"),
            OsString::from("/tmp/desktop.sock"),
            OsString::from("--request"),
            OsString::from("/tmp/request.json"),
            OsString::from("--timeout-ms"),
            OsString::from("2500"),
        ])
        .expect("parse");
        assert_eq!(parsed.socket, PathBuf::from("/tmp/desktop.sock"));
        assert_eq!(parsed.request, PathBuf::from("/tmp/request.json"));
        assert_eq!(parsed.timeout, Duration::from_millis(2_500));
    }

    #[test]
    fn refuses_missing_arguments_or_unbounded_timeout() {
        assert!(
            DriverCli::parse([OsString::from("driver")])
                .unwrap_err()
                .contains("missing --socket")
        );
        assert!(
            DriverCli::parse([
                OsString::from("driver"),
                OsString::from("--socket"),
                OsString::from("/tmp/desktop.sock"),
                OsString::from("--request"),
                OsString::from("/tmp/request.json"),
                OsString::from("--timeout-ms"),
                OsString::from("999999"),
            ])
            .unwrap_err()
            .contains("100 through 300000")
        );
    }
}
