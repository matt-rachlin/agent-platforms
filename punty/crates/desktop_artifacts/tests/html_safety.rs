use std::collections::BTreeMap;

use desktop_artifacts::{
    AccessPolicy, ArtifactHostPolicy, ArtifactId, ArtifactInteractionCommand,
    ArtifactInteractionError, ArtifactPatchOperation, ArtifactPreview, ArtifactRef,
    ArtifactRendererRegistry, HostBridgePolicy, MessageContent, MessageRenderContext,
    MessageRenderNode, MessageRendererRegistry, PatchOperationKind, ScriptPolicy,
};
use serde_json::json;

fn html_artifact() -> ArtifactRef {
    ArtifactRef {
        id: ArtifactId::new("artifact_html"),
        name: "interactive.html".to_string(),
        media_type: "text/html; charset=utf-8".to_string(),
        sha256: "abcdef0123456789".repeat(4),
        size_bytes: 512,
        metadata: BTreeMap::new(),
    }
}

#[test]
fn html_message_is_inert_and_requires_explicit_isolated_open() {
    let artifact = html_artifact();
    let rendered = MessageRendererRegistry::with_safe_defaults()
        .render(
            &MessageContent::HtmlArtifact {
                artifact: artifact.clone(),
                title: "Capability widget".to_string(),
            },
            &MessageRenderContext::default(),
        )
        .expect("HTML fallback should render");

    let MessageRenderNode::ArtifactCard { preview, .. } = rendered.node else {
        panic!("expected artifact card");
    };
    assert!(matches!(
        preview,
        ArtifactPreview::InertHtml {
            isolated_open_available: true,
            ..
        }
    ));
    let open = rendered
        .actions
        .iter()
        .find(|action| action.id == "open_isolated")
        .expect("isolated open action");
    assert!(open.requires_confirmation);

    let registry = ArtifactRendererRegistry::with_safe_defaults();
    let request = registry
        .isolated_open_request(&artifact)
        .expect("HTML renderer should create explicit open request");
    request
        .policy
        .validate_inert_html()
        .expect("built-in policy must remain fail-closed");
    assert!(!request.policy.inline_allowed);
    assert_eq!(request.policy.network, AccessPolicy::Deny);
    assert_eq!(request.policy.filesystem, AccessPolicy::Deny);
    assert_eq!(request.policy.scripts, ScriptPolicy::Disabled);
    assert_eq!(request.policy.host_bridge, HostBridgePolicy::Disabled);
    assert!(!request.policy.persistent_storage);
    assert!(request.policy.external_navigation_requires_confirmation);
}

#[test]
fn unsafe_html_policy_variants_are_rejected() {
    let mut policy = ArtifactHostPolicy::inert_html_default();
    policy.inline_allowed = true;
    assert!(policy.validate_inert_html().is_err());

    let mut policy = ArtifactHostPolicy::inert_html_default();
    policy.network = AccessPolicy::ExplicitAllowlist;
    assert!(policy.validate_inert_html().is_err());

    let mut policy = ArtifactHostPolicy::inert_html_default();
    policy.scripts = ScriptPolicy::IsolatedBridgeOnly;
    assert!(policy.validate_inert_html().is_err());
}

#[test]
fn interactive_state_patch_contract_is_bounded_and_schema_checked() {
    let valid = ArtifactInteractionCommand {
        artifact_id: ArtifactId::new("artifact_widget"),
        base_revision: 4,
        operations: vec![ArtifactPatchOperation {
            op: PatchOperationKind::Replace,
            path: "/selection/palette".to_string(),
            value: Some(json!("plum-charcoal")),
        }],
    };
    assert_eq!(valid.validate(), Ok(()));

    let missing_value = ArtifactInteractionCommand {
        artifact_id: ArtifactId::new("artifact_widget"),
        base_revision: 4,
        operations: vec![ArtifactPatchOperation {
            op: PatchOperationKind::Replace,
            path: "/selection/palette".to_string(),
            value: None,
        }],
    };
    assert_eq!(
        missing_value.validate(),
        Err(ArtifactInteractionError::MissingValue)
    );

    let too_many = ArtifactInteractionCommand {
        artifact_id: ArtifactId::new("artifact_widget"),
        base_revision: 4,
        operations: (0..=ArtifactInteractionCommand::MAX_OPERATIONS)
            .map(|index| ArtifactPatchOperation {
                op: PatchOperationKind::Remove,
                path: format!("/rows/{index}"),
                value: None,
            })
            .collect(),
    };
    assert_eq!(
        too_many.validate(),
        Err(ArtifactInteractionError::InvalidOperationCount)
    );
}
