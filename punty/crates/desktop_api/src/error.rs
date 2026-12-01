use serde_json::Value;
use thiserror::Error;

use crate::dto::ProblemDetails;

#[derive(Clone, Debug, Error, PartialEq)]
pub enum ApiError {
    #[error("invalid backend URL: {0}")]
    InvalidBaseUrl(String),
    #[error("credential provider failed: {0}")]
    Credential(String),
    #[error("backend transport failed: {0}")]
    Transport(String),
    #[error("backend returned HTTP {status}: {problem}")]
    Http {
        status: u16,
        problem: Box<NormalizedProblem>,
    },
    #[error("could not decode {context}: {detail}")]
    Decode { context: String, detail: String },
    #[error("backend protocol violation: {0}")]
    Protocol(String),
    #[error("backend response exceeded the {limit} byte safety limit")]
    ResponseTooLarge { limit: usize },
    #[error("request body exceeded the {limit} byte safety limit")]
    RequestTooLarge { limit: usize },
}

impl ApiError {
    pub fn status(&self) -> Option<u16> {
        match self {
            Self::Http { status, .. } => Some(*status),
            _ => None,
        }
    }

    pub fn is_authentication_failure(&self) -> bool {
        matches!(self.status(), Some(401 | 403))
    }

    /// Only transport setup/read queries should use automatic retries. Command callers must
    /// additionally know that the backend operation has an idempotency key.
    pub fn is_transient_transport(&self) -> bool {
        matches!(self, Self::Transport(_))
            || matches!(self.status(), Some(408 | 425 | 429 | 500 | 502 | 503 | 504))
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct NormalizedProblem {
    pub problem_type: String,
    pub title: String,
    pub status: u16,
    pub detail: String,
    pub code: String,
    pub instance: Option<String>,
    pub raw: Value,
}

impl std::fmt::Display for NormalizedProblem {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.detail)
    }
}

impl NormalizedProblem {
    pub fn from_body(status: u16, body: &[u8]) -> Self {
        let raw = serde_json::from_slice::<Value>(body)
            .unwrap_or_else(|_| Value::String(String::from_utf8_lossy(body).trim().to_owned()));
        if let Ok(problem) = serde_json::from_value::<ProblemDetails>(raw.clone()) {
            return Self {
                problem_type: problem.problem_type,
                title: problem.title,
                status,
                detail: problem.detail,
                code: problem.code,
                instance: problem.instance,
                raw,
            };
        }
        let detail = match raw.get("detail") {
            Some(Value::String(value)) => value.clone(),
            Some(value) => serde_json::to_string(value).unwrap_or_else(|_| "request failed".into()),
            None => raw
                .as_str()
                .filter(|value| !value.is_empty())
                .unwrap_or("request failed")
                .to_owned(),
        };
        let title = raw
            .get("title")
            .and_then(Value::as_str)
            .unwrap_or("Backend request failed")
            .to_owned();
        let code = raw
            .get("code")
            .and_then(Value::as_str)
            .unwrap_or("http_error")
            .to_owned();
        let instance = raw
            .get("instance")
            .and_then(Value::as_str)
            .map(str::to_owned);
        Self {
            problem_type: raw
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("about:blank")
                .to_owned(),
            title,
            status,
            detail,
            code,
            instance,
            raw,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_harness_and_fastapi_errors() {
        let harness = NormalizedProblem::from_body(
            409,
            br#"{"title":"State conflict","status":409,"detail":"changed","code":"conflict"}"#,
        );
        assert_eq!(harness.code, "conflict");
        assert_eq!(harness.detail, "changed");

        let validation = NormalizedProblem::from_body(
            422,
            br#"{"detail":[{"loc":["body","name"],"msg":"required"}]}"#,
        );
        assert!(validation.detail.contains("required"));
        assert_eq!(validation.code, "http_error");
    }
}
