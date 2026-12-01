use std::ffi::OsString;
use std::path::PathBuf;

use thiserror::Error;

pub const HELP: &str = "Punty native desktop\n\n\
Usage: punty-desktop [OPTIONS]\n\n\
Options:\n\
  --endpoint URL                 Python control-plane base URL\n\
  --token-env NAME              Environment variable containing the operator token\n\
  --mock                        Use the deterministic in-process transport\n\
  --fixture NAME                Load a named screenshot fixture (requires `fixtures` feature)\n\
  --layout ID_OR_PATH           Shipped/persisted layout ID or RON file\n\
  --screenshot-ready-file PATH  Atomically signal a settled fixture frame\n\
  --screenshot-width PX         Fixture viewport width (default 1920)\n\
  --screenshot-height PX        Fixture viewport height (default 1080)\n\
  --screenshot-scale-milli N    Fixture scale in thousandths (default 1000)\n\
  -h, --help                    Show this help\n\
  --version                     Show the version\n";

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct DesktopCli {
    pub endpoint: Option<String>,
    pub token_environment_variable: String,
    pub mock: bool,
    pub fixture: Option<String>,
    pub layout: Option<String>,
    pub screenshot_ready_file: Option<PathBuf>,
    pub screenshot_width: u16,
    pub screenshot_height: u16,
    pub screenshot_scale_milli: u16,
}

impl Default for DesktopCli {
    fn default() -> Self {
        Self {
            endpoint: None,
            token_environment_variable: "PUNTY_OPERATOR_TOKEN".to_owned(),
            mock: false,
            fixture: None,
            layout: None,
            screenshot_ready_file: None,
            screenshot_width: 1_920,
            screenshot_height: 1_080,
            screenshot_scale_milli: 1_000,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum CliRequest {
    Run(DesktopCli),
    Help,
    Version,
}

impl DesktopCli {
    pub fn parse_environment() -> Result<CliRequest, CliError> {
        Self::parse_from(std::env::args_os())
    }

    pub fn parse_from(
        values: impl IntoIterator<Item = impl Into<OsString>>,
    ) -> Result<CliRequest, CliError> {
        let mut arguments = values.into_iter().map(Into::into);
        let _program = arguments.next();
        let mut cli = Self::default();
        let pending: Vec<OsString> = arguments.collect();
        let mut index = 0;
        while index < pending.len() {
            let raw = pending[index]
                .to_str()
                .ok_or(CliError::NonUnicodeArgument)?;
            let (flag, inline) = raw
                .split_once('=')
                .map_or((raw, None), |(flag, value)| (flag, Some(value)));
            match flag {
                "-h" | "--help" => return Ok(CliRequest::Help),
                "--version" => return Ok(CliRequest::Version),
                "--mock" => {
                    if inline.is_some() {
                        return Err(CliError::UnexpectedValue(flag.to_owned()));
                    }
                    cli.mock = true;
                }
                "--endpoint" => cli.endpoint = Some(value(flag, inline, &pending, &mut index)?),
                "--token-env" => {
                    cli.token_environment_variable = value(flag, inline, &pending, &mut index)?
                }
                "--fixture" => {
                    cli.fixture = Some(value(flag, inline, &pending, &mut index)?);
                    cli.mock = true;
                }
                "--layout" => cli.layout = Some(value(flag, inline, &pending, &mut index)?),
                "--screenshot-ready-file" => {
                    cli.screenshot_ready_file =
                        Some(PathBuf::from(value(flag, inline, &pending, &mut index)?))
                }
                "--screenshot-width" => {
                    cli.screenshot_width =
                        pixels(flag, &value(flag, inline, &pending, &mut index)?)?
                }
                "--screenshot-height" => {
                    cli.screenshot_height =
                        pixels(flag, &value(flag, inline, &pending, &mut index)?)?
                }
                "--screenshot-scale-milli" => {
                    let parsed = value(flag, inline, &pending, &mut index)?
                        .parse::<u16>()
                        .map_err(|_| CliError::InvalidNumber(flag.to_owned()))?;
                    if !(500..=4_000).contains(&parsed) {
                        return Err(CliError::InvalidNumber(flag.to_owned()));
                    }
                    cli.screenshot_scale_milli = parsed;
                }
                value if value.starts_with('-') => {
                    return Err(CliError::UnknownOption(value.to_owned()));
                }
                value => return Err(CliError::UnexpectedPositional(value.to_owned())),
            }
            index += 1;
        }
        if cli.screenshot_ready_file.is_some() && cli.fixture.is_none() {
            return Err(CliError::ReadinessRequiresFixture);
        }
        Ok(CliRequest::Run(cli))
    }
}

fn value(
    flag: &str,
    inline: Option<&str>,
    arguments: &[OsString],
    index: &mut usize,
) -> Result<String, CliError> {
    let value = if let Some(value) = inline {
        value.to_owned()
    } else {
        *index += 1;
        arguments
            .get(*index)
            .ok_or_else(|| CliError::MissingValue(flag.to_owned()))?
            .to_str()
            .ok_or(CliError::NonUnicodeArgument)?
            .to_owned()
    };
    if value.trim().is_empty() {
        return Err(CliError::MissingValue(flag.to_owned()));
    }
    Ok(value)
}

fn pixels(flag: &str, value: &str) -> Result<u16, CliError> {
    let value = value
        .parse::<u16>()
        .map_err(|_| CliError::InvalidNumber(flag.to_owned()))?;
    if !(320..=16_384).contains(&value) {
        return Err(CliError::InvalidNumber(flag.to_owned()));
    }
    Ok(value)
}

#[derive(Clone, Debug, Error, Eq, PartialEq)]
pub enum CliError {
    #[error("command-line arguments must be valid Unicode")]
    NonUnicodeArgument,
    #[error("unknown option {0}")]
    UnknownOption(String),
    #[error("unexpected positional argument {0}")]
    UnexpectedPositional(String),
    #[error("option {0} requires a value")]
    MissingValue(String),
    #[error("option {0} does not accept a value")]
    UnexpectedValue(String),
    #[error("option {0} has an invalid or unsafe numeric value")]
    InvalidNumber(String),
    #[error("--screenshot-ready-file requires --fixture")]
    ReadinessRequiresFixture,
    #[error("{0}")]
    Runtime(String),
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_all_runtime_controls() {
        let parsed = DesktopCli::parse_from([
            "desktop",
            "--endpoint=http://127.0.0.1:9000",
            "--token-env",
            "CUSTOM_TOKEN",
            "--mock",
            "--layout",
            "focus-transcript",
        ])
        .expect("parse");
        let CliRequest::Run(parsed) = parsed else {
            panic!("run expected");
        };
        assert_eq!(parsed.endpoint.as_deref(), Some("http://127.0.0.1:9000"));
        assert_eq!(parsed.token_environment_variable, "CUSTOM_TOKEN");
        assert!(parsed.mock);
        assert_eq!(parsed.layout.as_deref(), Some("focus-transcript"));
    }

    #[test]
    fn fixture_enables_mock_and_bounds_screenshot_contract() {
        let CliRequest::Run(parsed) = DesktopCli::parse_from([
            "desktop",
            "--fixture",
            "full-workbench",
            "--screenshot-ready-file",
            "/tmp/ready.json",
            "--screenshot-width",
            "2048",
        ])
        .expect("parse") else {
            panic!("run expected");
        };
        assert!(parsed.mock);
        assert_eq!(parsed.screenshot_width, 2048);
        assert!(parsed.screenshot_ready_file.is_some());
        assert!(matches!(
            DesktopCli::parse_from(["desktop", "--screenshot-ready-file", "/tmp/ready"]),
            Err(CliError::ReadinessRequiresFixture)
        ));
    }
}
