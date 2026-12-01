use desktop_testing::{
    FixtureScenario, FixtureViewport, SCREENSHOT_READINESS_VERSION, ScreenshotReadiness,
    ScreenshotReadinessError,
};

#[test]
fn settled_readiness_matches_the_script_contract() {
    let viewport = FixtureViewport::new(1920, 1080, 1_000);
    let readiness = ScreenshotReadiness::ready(FixtureScenario::FullWorkbench, viewport, 3);
    assert_eq!(readiness.version, SCREENSHOT_READINESS_VERSION);
    assert_eq!(
        readiness.validate_for_capture(FixtureScenario::FullWorkbench, viewport),
        Ok(())
    );

    let value = serde_json::to_value(&readiness).expect("readiness serializes");
    assert_eq!(value["ready"], true);
    assert_eq!(value["scenario"], "full-workbench");
    assert_eq!(value["viewport"]["width"], 1920);
    assert_eq!(value["pending_effects"], 0);
    assert_eq!(value["animations_disabled"], true);
}

#[test]
fn readiness_fails_closed_for_unsettled_or_mismatched_frames() {
    let viewport = FixtureViewport::new(1920, 1080, 1_000);
    let mut readiness = ScreenshotReadiness::ready(FixtureScenario::FullWorkbench, viewport, 3);
    readiness.pending_effects = 1;
    assert_eq!(
        readiness.validate_for_capture(FixtureScenario::FullWorkbench, viewport),
        Err(ScreenshotReadinessError::NotSettled)
    );

    let readiness = ScreenshotReadiness::ready(FixtureScenario::FullWorkbench, viewport, 3);
    assert_eq!(
        readiness.validate_for_capture(FixtureScenario::FailedRun, viewport),
        Err(ScreenshotReadinessError::ScenarioMismatch)
    );
    assert_eq!(
        readiness.validate_for_capture(
            FixtureScenario::FullWorkbench,
            FixtureViewport::new(1660, 930, 1_000)
        ),
        Err(ScreenshotReadinessError::ViewportMismatch)
    );
}
