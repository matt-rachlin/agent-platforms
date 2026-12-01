use std::collections::BTreeSet;

use desktop_components::{
    UI_INTERACTION_PROTOCOL_VERSION, UiId, UiInteraction, UiInteractionRequest,
    UiInteractionResponse, UiTargetSnapshot,
};
use serde::{Deserialize, Serialize};
use thiserror::Error;

use crate::FixtureScenario;

pub const DESKTOP_WORKFLOW_VERSION: u16 = 1;
pub const MAX_WORKFLOW_STEPS: usize = 256;

/// A deterministic compositor workflow. Interaction steps are translated to
/// the framework-neutral desktop interaction protocol; screenshot steps remain
/// owned by the compositor harness so every image receives the same sizing
/// validation as the final capture.
#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DesktopWorkflow {
    pub version: u16,
    pub name: String,
    pub scenario: FixtureScenario,
    pub steps: Vec<DesktopWorkflowStep>,
}

impl DesktopWorkflow {
    pub fn validate(&self) -> Result<(), DesktopWorkflowValidationError> {
        if self.version != DESKTOP_WORKFLOW_VERSION {
            return Err(DesktopWorkflowValidationError::UnsupportedVersion(
                self.version,
            ));
        }
        validate_artifact_name(&self.name)
            .map_err(|()| DesktopWorkflowValidationError::InvalidWorkflowName)?;
        if self.steps.is_empty() {
            return Err(DesktopWorkflowValidationError::Empty);
        }
        if self.steps.len() > MAX_WORKFLOW_STEPS {
            return Err(DesktopWorkflowValidationError::TooManySteps {
                count: self.steps.len(),
                maximum: MAX_WORKFLOW_STEPS,
            });
        }

        let mut step_ids = BTreeSet::new();
        let mut screenshot_names = BTreeSet::new();
        for step in &self.steps {
            let id = step.id();
            validate_artifact_name(id)
                .map_err(|()| DesktopWorkflowValidationError::InvalidStepId(id.to_owned()))?;
            if !step_ids.insert(id) {
                return Err(DesktopWorkflowValidationError::DuplicateStepId(
                    id.to_owned(),
                ));
            }
            step.validate()?;
            if let DesktopWorkflowStep::Screenshot { name, .. } = step
                && !screenshot_names.insert(name.as_str())
            {
                return Err(DesktopWorkflowValidationError::DuplicateScreenshotName(
                    name.clone(),
                ));
            }
        }
        Ok(())
    }

    pub fn validate_for_scenario(
        &self,
        expected: FixtureScenario,
    ) -> Result<(), DesktopWorkflowValidationError> {
        self.validate()?;
        if self.scenario != expected {
            return Err(DesktopWorkflowValidationError::ScenarioMismatch {
                expected,
                actual: self.scenario,
            });
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum DesktopWorkflowStep {
    Click {
        id: String,
        target: UiId,
    },
    Type {
        id: String,
        target: UiId,
        text: String,
        #[serde(default)]
        replace: bool,
    },
    Key {
        id: String,
        keystroke: String,
    },
    WaitFor {
        id: String,
        target: UiId,
        state: WorkflowTargetState,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        value: Option<String>,
    },
    Screenshot {
        id: String,
        name: String,
    },
}

impl DesktopWorkflowStep {
    pub fn id(&self) -> &str {
        match self {
            Self::Click { id, .. }
            | Self::Type { id, .. }
            | Self::Key { id, .. }
            | Self::WaitFor { id, .. }
            | Self::Screenshot { id, .. } => id,
        }
    }

    pub fn interaction_request(&self, sequence: u64) -> Option<UiInteractionRequest> {
        let interaction = match self {
            Self::Click { target, .. } => UiInteraction::Click {
                target: target.clone(),
            },
            Self::Type {
                target,
                text,
                replace,
                ..
            } => UiInteraction::Type {
                target: target.clone(),
                text: text.clone(),
                replace: *replace,
            },
            Self::Key { keystroke, .. } => UiInteraction::Key {
                keystroke: keystroke.clone(),
            },
            Self::WaitFor { target, .. } => UiInteraction::Inspect {
                target: target.clone(),
            },
            Self::Screenshot { .. } => return None,
        };
        Some(UiInteractionRequest::new(sequence, interaction))
    }

    pub fn wait_condition_matches(&self, snapshot: &UiTargetSnapshot) -> bool {
        let Self::WaitFor {
            target,
            state,
            value,
            ..
        } = self
        else {
            return false;
        };
        if snapshot.id != *target {
            return false;
        }
        match state {
            WorkflowTargetState::Present => true,
            WorkflowTargetState::Enabled => !snapshot.disabled,
            WorkflowTargetState::Disabled => snapshot.disabled,
            WorkflowTargetState::ValueEquals => snapshot.value.as_ref() == value.as_ref(),
        }
    }

    fn validate(&self) -> Result<(), DesktopWorkflowValidationError> {
        match self {
            Self::Click { target, .. } => UiInteraction::Click {
                target: target.clone(),
            }
            .validate()
            .map_err(|error| DesktopWorkflowValidationError::InvalidInteraction {
                step_id: self.id().to_owned(),
                message: error.to_string(),
            }),
            Self::Type {
                target,
                text,
                replace,
                ..
            } => UiInteraction::Type {
                target: target.clone(),
                text: text.clone(),
                replace: *replace,
            }
            .validate()
            .map_err(|error| DesktopWorkflowValidationError::InvalidInteraction {
                step_id: self.id().to_owned(),
                message: error.to_string(),
            }),
            Self::Key { keystroke, .. } => UiInteraction::Key {
                keystroke: keystroke.clone(),
            }
            .validate()
            .map_err(|error| DesktopWorkflowValidationError::InvalidInteraction {
                step_id: self.id().to_owned(),
                message: error.to_string(),
            }),
            Self::WaitFor {
                target,
                state,
                value,
                ..
            } => {
                UiInteraction::Inspect {
                    target: target.clone(),
                }
                .validate()
                .map_err(|error| {
                    DesktopWorkflowValidationError::InvalidInteraction {
                        step_id: self.id().to_owned(),
                        message: error.to_string(),
                    }
                })?;
                match (state, value) {
                    (WorkflowTargetState::ValueEquals, Some(_))
                    | (WorkflowTargetState::Present, None)
                    | (WorkflowTargetState::Enabled, None)
                    | (WorkflowTargetState::Disabled, None) => Ok(()),
                    (WorkflowTargetState::ValueEquals, None) => Err(
                        DesktopWorkflowValidationError::MissingExpectedValue(self.id().to_owned()),
                    ),
                    (_, Some(_)) => Err(DesktopWorkflowValidationError::UnexpectedExpectedValue(
                        self.id().to_owned(),
                    )),
                }
            }
            Self::Screenshot { name, .. } => validate_artifact_name(name)
                .map_err(|()| DesktopWorkflowValidationError::InvalidScreenshotName(name.clone())),
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum WorkflowTargetState {
    Present,
    Enabled,
    Disabled,
    ValueEquals,
}

/// Validate the response envelope before a driver or shell harness uses its
/// success bit. A failed interaction is still a valid response, which lets
/// bounded `wait_for` loops retry missing or not-yet-matching targets.
pub fn validate_ui_interaction_response(
    request: &UiInteractionRequest,
    response: &UiInteractionResponse,
) -> Result<(), UiInteractionResponseContractError> {
    if response.version != UI_INTERACTION_PROTOCOL_VERSION {
        return Err(UiInteractionResponseContractError::UnsupportedVersion(
            response.version,
        ));
    }
    if response.sequence != request.sequence {
        return Err(UiInteractionResponseContractError::SequenceMismatch {
            expected: request.sequence,
            actual: response.sequence,
        });
    }
    if response.success {
        if response.error.is_some() {
            return Err(UiInteractionResponseContractError::UnexpectedError);
        }
        let expected_target = match &request.interaction {
            UiInteraction::Click { target }
            | UiInteraction::Type { target, .. }
            | UiInteraction::Inspect { target } => Some(target),
            UiInteraction::Key { .. } => None,
        };
        if let Some(expected_target) = expected_target {
            let Some(actual_target) = response.target.as_ref().map(|target| &target.id) else {
                return Err(UiInteractionResponseContractError::MissingTarget);
            };
            if actual_target != expected_target {
                return Err(UiInteractionResponseContractError::TargetMismatch {
                    expected: expected_target.clone(),
                    actual: actual_target.clone(),
                });
            }
        }
    } else if response
        .error
        .as_deref()
        .is_none_or(|message| message.trim().is_empty())
    {
        return Err(UiInteractionResponseContractError::MissingFailureMessage);
    }
    Ok(())
}

fn validate_artifact_name(value: &str) -> Result<(), ()> {
    if !value.is_empty()
        && value.len() <= 64
        && value
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || "._-".contains(character))
    {
        Ok(())
    } else {
        Err(())
    }
}

#[derive(Clone, Debug, Eq, Error, PartialEq)]
pub enum DesktopWorkflowValidationError {
    #[error("unsupported desktop workflow version {0}")]
    UnsupportedVersion(u16),
    #[error("desktop workflow name must be a safe non-empty artifact name")]
    InvalidWorkflowName,
    #[error("desktop workflow must contain at least one step")]
    Empty,
    #[error("desktop workflow has {count} steps; maximum is {maximum}")]
    TooManySteps { count: usize, maximum: usize },
    #[error("desktop workflow step ID is invalid: {0}")]
    InvalidStepId(String),
    #[error("desktop workflow step ID is duplicated: {0}")]
    DuplicateStepId(String),
    #[error("desktop workflow step {step_id} is invalid: {message}")]
    InvalidInteraction { step_id: String, message: String },
    #[error("desktop workflow wait step {0} requires an expected value")]
    MissingExpectedValue(String),
    #[error("desktop workflow wait step {0} only permits a value with value_equals")]
    UnexpectedExpectedValue(String),
    #[error("desktop workflow screenshot name is invalid: {0}")]
    InvalidScreenshotName(String),
    #[error("desktop workflow screenshot name is duplicated: {0}")]
    DuplicateScreenshotName(String),
    #[error("workflow scenario {actual:?} does not match requested scenario {expected:?}")]
    ScenarioMismatch {
        expected: FixtureScenario,
        actual: FixtureScenario,
    },
}

#[derive(Clone, Debug, Eq, Error, PartialEq)]
pub enum UiInteractionResponseContractError {
    #[error("unsupported UI interaction response version {0}")]
    UnsupportedVersion(u16),
    #[error("UI interaction response sequence {actual} does not match request {expected}")]
    SequenceMismatch { expected: u64, actual: u64 },
    #[error("successful UI interaction response included an error")]
    UnexpectedError,
    #[error("successful targeted UI interaction response omitted its target snapshot")]
    MissingTarget,
    #[error("UI interaction response target {actual:?} does not match request {expected:?}")]
    TargetMismatch { expected: UiId, actual: UiId },
    #[error("failed UI interaction response omitted its error message")]
    MissingFailureMessage,
}
