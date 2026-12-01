use desktop_components::{UiId, UiInteraction, UiInteractionResponse, UiTargetSnapshot};
use desktop_testing::{
    DESKTOP_WORKFLOW_VERSION, DesktopWorkflow, DesktopWorkflowStep, DesktopWorkflowValidationError,
    FixtureScenario, UiInteractionResponseContractError, WorkflowTargetState,
    validate_ui_interaction_response,
};

fn sample_workflow() -> DesktopWorkflow {
    DesktopWorkflow {
        version: DESKTOP_WORKFLOW_VERSION,
        name: "composer-send".into(),
        scenario: FixtureScenario::FullWorkbench,
        steps: vec![
            DesktopWorkflowStep::Click {
                id: "focus-composer".into(),
                target: UiId::from("composer.input"),
            },
            DesktopWorkflowStep::Type {
                id: "enter-message".into(),
                target: UiId::from("composer.input"),
                text: "Ship the deterministic build".into(),
                replace: true,
            },
            DesktopWorkflowStep::Key {
                id: "submit-message".into(),
                keystroke: "enter".into(),
            },
            DesktopWorkflowStep::WaitFor {
                id: "confirm-draft-cleared".into(),
                target: UiId::from("composer.input"),
                state: WorkflowTargetState::ValueEquals,
                value: Some(String::new()),
            },
            DesktopWorkflowStep::Screenshot {
                id: "capture-result".into(),
                name: "sent".into(),
            },
        ],
    }
}

#[test]
fn workflow_round_trip_preserves_stable_id_actions_and_capture_boundaries() {
    let workflow = sample_workflow();
    workflow.validate().expect("valid workflow");

    let encoded = serde_json::to_string_pretty(&workflow).expect("serialize workflow");
    let decoded: DesktopWorkflow = serde_json::from_str(&encoded).expect("deserialize workflow");
    assert_eq!(decoded, workflow);
    assert_eq!(decoded.steps[0].id(), "focus-composer");
    assert!(matches!(
        decoded.steps[1]
            .interaction_request(2)
            .expect("interaction")
            .interaction,
        UiInteraction::Type { target, replace: true, .. }
            if target == UiId::from("composer.input")
    ));
    assert!(decoded.steps[4].interaction_request(5).is_none());
}

#[test]
fn workflows_fail_closed_for_mismatch_duplicates_and_bad_wait_values() {
    let workflow = sample_workflow();
    assert!(matches!(
        workflow.validate_for_scenario(FixtureScenario::FailedRun),
        Err(DesktopWorkflowValidationError::ScenarioMismatch { .. })
    ));

    let mut duplicate = workflow.clone();
    duplicate.steps.push(DesktopWorkflowStep::Screenshot {
        id: "capture-result-2".into(),
        name: "sent".into(),
    });
    assert_eq!(
        duplicate.validate(),
        Err(DesktopWorkflowValidationError::DuplicateScreenshotName(
            "sent".into()
        ))
    );

    let mut missing_value = workflow;
    missing_value.steps[3] = DesktopWorkflowStep::WaitFor {
        id: "wait".into(),
        target: UiId::from("composer.input"),
        state: WorkflowTargetState::ValueEquals,
        value: None,
    };
    assert_eq!(
        missing_value.validate(),
        Err(DesktopWorkflowValidationError::MissingExpectedValue(
            "wait".into()
        ))
    );
}

#[test]
fn wait_conditions_use_inspected_target_state() {
    let step = DesktopWorkflowStep::WaitFor {
        id: "wait-disabled".into(),
        target: UiId::from("composer.send"),
        state: WorkflowTargetState::Disabled,
        value: None,
    };
    let snapshot = UiTargetSnapshot {
        id: UiId::from("composer.send"),
        kind: "button".into(),
        role: desktop_components::UiRole::Button,
        label: Some("Send".into()),
        disabled: true,
        value: None,
    };
    assert!(step.wait_condition_matches(&snapshot));
}

#[test]
fn response_contract_rejects_wrong_correlation_or_target() {
    let request = DesktopWorkflowStep::Click {
        id: "send".into(),
        target: UiId::from("composer.send"),
    }
    .interaction_request(9)
    .expect("request");
    let target = UiTargetSnapshot {
        id: UiId::from("composer.send"),
        kind: "button".into(),
        role: desktop_components::UiRole::Button,
        label: Some("Send".into()),
        disabled: false,
        value: None,
    };
    let response = UiInteractionResponse::success(9, 14, Some(target));
    assert_eq!(
        validate_ui_interaction_response(&request, &response),
        Ok(())
    );

    let wrong_sequence = UiInteractionResponse {
        sequence: 10,
        ..response.clone()
    };
    assert!(matches!(
        validate_ui_interaction_response(&request, &wrong_sequence),
        Err(UiInteractionResponseContractError::SequenceMismatch { .. })
    ));

    let wrong_target = UiInteractionResponse::success(
        9,
        14,
        Some(UiTargetSnapshot {
            id: UiId::from("composer.cancel"),
            ..response.target.expect("target")
        }),
    );
    assert!(matches!(
        validate_ui_interaction_response(&request, &wrong_target),
        Err(UiInteractionResponseContractError::TargetMismatch { .. })
    ));
}

#[test]
fn shipped_transcript_workflow_is_valid_and_exercises_every_driver_action() {
    let workflow: DesktopWorkflow =
        serde_json::from_str(include_str!("../workflows/transcript-search.json"))
            .expect("workflow JSON");
    workflow
        .validate_for_scenario(FixtureScenario::FullWorkbench)
        .expect("valid shipped workflow");

    assert!(
        workflow
            .steps
            .iter()
            .any(|step| matches!(step, DesktopWorkflowStep::Click { .. }))
    );
    assert!(
        workflow
            .steps
            .iter()
            .any(|step| matches!(step, DesktopWorkflowStep::Type { .. }))
    );
    assert!(
        workflow
            .steps
            .iter()
            .any(|step| matches!(step, DesktopWorkflowStep::Key { .. }))
    );
    assert!(
        workflow
            .steps
            .iter()
            .any(|step| matches!(step, DesktopWorkflowStep::WaitFor { .. }))
    );
    assert!(
        workflow
            .steps
            .iter()
            .any(|step| matches!(step, DesktopWorkflowStep::Screenshot { .. }))
    );
}
