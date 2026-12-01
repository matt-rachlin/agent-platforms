use std::collections::HashSet;

use desktop_artifacts::{ApprovalCardState, ArtifactPreview, MessageContent};
use desktop_testing::{
    DeterministicFixtureProvider, FIXTURE_SCHEMA_VERSION, FIXTURE_TIMESTAMP, FixtureProvider,
    FixtureScenario,
};

#[test]
fn every_required_scenario_is_registered_and_deterministic() {
    let provider = DeterministicFixtureProvider;
    assert_eq!(provider.scenarios(), &FixtureScenario::ALL);

    for scenario in FixtureScenario::ALL {
        let first = provider.load(scenario).expect("known scenario");
        let second = provider.load(scenario).expect("known scenario");
        assert_eq!(first, second, "fixture {scenario:?} drifted in-process");
        assert_eq!(first.schema_version, FIXTURE_SCHEMA_VERSION);
        assert_eq!(first.generated_at, FIXTURE_TIMESTAMP);
        assert_eq!(first.scenario, scenario);
        assert_eq!(
            serde_json::to_vec(&first).expect("serializable"),
            serde_json::to_vec(&second).expect("serializable")
        );
    }
}

#[test]
fn full_workbench_populates_every_major_surface() {
    let fixture = DeterministicFixtureProvider
        .load(FixtureScenario::FullWorkbench)
        .expect("full fixture");
    assert!(!fixture.tasks.is_empty());
    assert!(!fixture.agents.is_empty());
    assert!(!fixture.topology_edges.is_empty());
    assert!(!fixture.transcript.is_empty());
    assert!(!fixture.terminal.is_empty());
    assert!(fixture.file_tree.node_count() > 3);
    assert!(!fixture.conversations.is_empty());
    assert_eq!(fixture.config_pages.len(), 5);
    assert!(fixture.transcript.iter().any(|entry| {
        matches!(
            &entry.content,
            MessageContent::HtmlArtifact { artifact, .. } if artifact.media_type == "text/html"
        )
    }));
}

#[test]
fn waiting_approval_and_failure_have_visible_semantic_states() {
    let provider = DeterministicFixtureProvider;
    let approval = provider
        .load(FixtureScenario::WaitingApproval)
        .expect("approval fixture");
    assert_eq!(approval.run.activity, "waiting_for_approval");
    assert!(approval.transcript.iter().any(|entry| {
        matches!(
            entry.content,
            MessageContent::Approval {
                state: ApprovalCardState::Pending,
                ..
            }
        )
    }));

    let failed = provider
        .load(FixtureScenario::FailedRun)
        .expect("failure fixture");
    assert_eq!(failed.run.state, "failed");
    assert!(failed.tasks.iter().any(|task| task.state == "failed"));
    assert!(
        failed
            .terminal
            .iter()
            .any(|record| record.level == desktop_terminal::LogLevel::Error)
    );
}

#[test]
fn long_transcript_has_ten_thousand_ordered_unique_rows() {
    let fixture = DeterministicFixtureProvider
        .load(FixtureScenario::LongTranscript)
        .expect("long transcript fixture");
    assert_eq!(fixture.transcript.len(), 10_000);
    assert_eq!(
        fixture.transcript.first().map(|entry| entry.sequence),
        Some(1)
    );
    assert_eq!(
        fixture.transcript.last().map(|entry| entry.sequence),
        Some(10_000)
    );
    let ids: HashSet<&str> = fixture
        .transcript
        .iter()
        .map(|entry| entry.event_id.as_str())
        .collect();
    assert_eq!(ids.len(), 10_000);
    assert!(
        fixture
            .transcript
            .windows(2)
            .all(|window| window[1].sequence == window[0].sequence + 1)
    );
}

#[test]
fn deep_tree_and_configuration_notebook_cover_stress_surfaces() {
    let provider = DeterministicFixtureProvider;
    let deep = provider
        .load(FixtureScenario::DeepTree)
        .expect("deep tree fixture");
    assert!(deep.file_tree.max_depth() >= 66);

    let config = provider
        .load(FixtureScenario::ConfigPages)
        .expect("configuration fixture");
    let page_ids: Vec<&str> = config
        .config_pages
        .iter()
        .map(|page| page.id.as_str())
        .collect();
    assert_eq!(page_ids, ["tools", "kb", "agent", "cron", "conf"]);
    assert!(
        config
            .config_pages
            .iter()
            .all(|page| !page.items.is_empty())
    );
    assert_eq!(config.selected_config_page, "conf");
}

#[test]
fn artifact_preview_type_is_framework_neutral() {
    let fixture = DeterministicFixtureProvider
        .load(FixtureScenario::FullWorkbench)
        .expect("full fixture");
    let artifact = fixture
        .transcript
        .iter()
        .find_map(|entry| match &entry.content {
            MessageContent::HtmlArtifact { artifact, .. } => Some(artifact.clone()),
            _ => None,
        })
        .expect("HTML artifact fixture");
    let preview =
        desktop_artifacts::ArtifactRendererRegistry::with_safe_defaults().preview(&artifact);
    assert!(matches!(preview, ArtifactPreview::InertHtml { .. }));
}
