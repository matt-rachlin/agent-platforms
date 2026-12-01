from punty.policy.engine import PolicyEngine, attenuate_grants
from punty.policy.models import GrantSet


def test_attenuation_only_reduces_authority() -> None:
    parent = GrantSet(
        tools={"workspace.read", "workspace.write", "shell.exec"},
        max_side_effect="workspace_write",
        allow_network=False,
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    proposed = GrantSet(
        tools={"workspace.read", "shell.exec", "host.reboot"},
        max_side_effect="host_control",
        allow_network=True,
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=False,
        max_children=0,
    )
    effective = attenuate_grants(parent, proposed)
    assert effective.tools == {"workspace.read", "shell.exec"}
    assert effective.max_side_effect == "workspace_write"
    assert effective.allow_network is False
    assert effective.may_spawn_agents is False


def test_tool_denial_and_network_approval() -> None:
    grants = GrantSet(tools={"http.get"}, max_side_effect="external_read", allow_network=False)
    engine = PolicyEngine(grants)
    denied = engine.evaluate_tool(grants, "shell.exec", "workspace_write", False)
    assert not denied.allowed and not denied.requires_approval
    approval = engine.evaluate_tool(grants, "http.get", "external_read", True)
    assert not approval.allowed and approval.requires_approval
