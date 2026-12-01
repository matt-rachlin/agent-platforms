use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::FixtureScenario;

pub const SCREENSHOT_READINESS_VERSION: u32 = 1;

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct FixtureViewport {
    pub width: u32,
    pub height: u32,
    pub scale_milli: u32,
}

impl FixtureViewport {
    pub const fn new(width: u32, height: u32, scale_milli: u32) -> Self {
        Self {
            width,
            height,
            scale_milli,
        }
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub struct ScreenshotReadiness {
    pub version: u32,
    pub ready: bool,
    pub scenario: FixtureScenario,
    pub frame: u64,
    pub pending_effects: u32,
    pub animations_disabled: bool,
    pub viewport: FixtureViewport,
    pub theme_id: String,
    pub density_id: String,
    pub fixture_revision: String,
}

impl ScreenshotReadiness {
    pub fn ready(scenario: FixtureScenario, viewport: FixtureViewport, frame: u64) -> Self {
        Self {
            version: SCREENSHOT_READINESS_VERSION,
            ready: true,
            scenario,
            frame,
            pending_effects: 0,
            animations_disabled: true,
            viewport,
            theme_id: "plum-charcoal".to_string(),
            density_id: "compact".to_string(),
            fixture_revision: "desktop-fixtures-v1".to_string(),
        }
    }

    pub fn validate_for_capture(
        &self,
        expected_scenario: FixtureScenario,
        expected_viewport: FixtureViewport,
    ) -> Result<(), ScreenshotReadinessError> {
        if self.version != SCREENSHOT_READINESS_VERSION {
            return Err(ScreenshotReadinessError::UnsupportedVersion(self.version));
        }
        if !self.ready || self.pending_effects != 0 || self.frame == 0 {
            return Err(ScreenshotReadinessError::NotSettled);
        }
        if !self.animations_disabled {
            return Err(ScreenshotReadinessError::AnimationsEnabled);
        }
        if self.scenario != expected_scenario {
            return Err(ScreenshotReadinessError::ScenarioMismatch);
        }
        if self.viewport != expected_viewport {
            return Err(ScreenshotReadinessError::ViewportMismatch);
        }
        if self.theme_id.is_empty()
            || self.density_id.is_empty()
            || self.fixture_revision.is_empty()
        {
            return Err(ScreenshotReadinessError::MissingDeterminismMetadata);
        }
        Ok(())
    }
}

#[derive(Debug, Error, Clone, Eq, PartialEq)]
pub enum ScreenshotReadinessError {
    #[error("unsupported screenshot readiness version {0}")]
    UnsupportedVersion(u32),
    #[error("desktop has not rendered a settled frame")]
    NotSettled,
    #[error("animations must be disabled in screenshot mode")]
    AnimationsEnabled,
    #[error("readiness scenario does not match the requested fixture")]
    ScenarioMismatch,
    #[error("readiness viewport does not match the compositor output")]
    ViewportMismatch,
    #[error("readiness metadata is incomplete")]
    MissingDeterminismMetadata,
}
