use std::fmt::{Debug, Formatter};
use std::sync::{Arc, RwLock};

use async_trait::async_trait;

use crate::error::ApiError;

/// A bearer value whose `Debug` implementation can never print the credential.
#[derive(Clone, Eq, PartialEq)]
pub struct BearerCredential(String);

impl BearerCredential {
    pub fn new(value: impl Into<String>) -> Result<Self, ApiError> {
        let value = value.into();
        if value.trim().len() < 32 {
            return Err(ApiError::Credential(
                "operator credentials must contain at least 32 characters".to_owned(),
            ));
        }
        Ok(Self(value))
    }

    pub(crate) fn expose(&self) -> &str {
        &self.0
    }
}

impl Debug for BearerCredential {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter.write_str("BearerCredential([REDACTED])")
    }
}

#[async_trait]
pub trait CredentialProvider: Send + Sync {
    async fn bearer(&self) -> Result<Option<BearerCredential>, ApiError>;
}

#[derive(Debug, Default)]
pub struct NoCredential;

#[async_trait]
impl CredentialProvider for NoCredential {
    async fn bearer(&self) -> Result<Option<BearerCredential>, ApiError> {
        Ok(None)
    }
}

/// Mutable in-memory provider for development and tests. Production composition should replace
/// it with the desktop-native keyring adapter; UI state must never contain this value.
#[derive(Clone, Default)]
pub struct StaticCredentialProvider {
    credential: Arc<RwLock<Option<BearerCredential>>>,
}

impl Debug for StaticCredentialProvider {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("StaticCredentialProvider")
            .field("credential", &"[REDACTED]")
            .finish()
    }
}

impl StaticCredentialProvider {
    pub fn new(credential: BearerCredential) -> Self {
        Self {
            credential: Arc::new(RwLock::new(Some(credential))),
        }
    }

    pub fn replace(&self, credential: Option<BearerCredential>) {
        if let Ok(mut value) = self.credential.write() {
            *value = credential;
        }
    }
}

#[async_trait]
impl CredentialProvider for StaticCredentialProvider {
    async fn bearer(&self) -> Result<Option<BearerCredential>, ApiError> {
        self.credential
            .read()
            .map(|value| value.clone())
            .map_err(|_| ApiError::Credential("credential lock was poisoned".to_owned()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn debug_output_is_redacted() {
        let token = BearerCredential::new("x".repeat(40)).expect("valid token");
        assert_eq!(format!("{token:?}"), "BearerCredential([REDACTED])");
        assert!(!format!("{:?}", StaticCredentialProvider::new(token)).contains(&"x".repeat(40)));
    }
}
