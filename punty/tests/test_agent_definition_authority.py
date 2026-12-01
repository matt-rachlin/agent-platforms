"""The agent-definition surface: versions pin content, and every rejection is typed.

``agent.instance_created`` records ``definition_version`` as lineage. If the content
behind a version can change, that pointer stops identifying what the instance ran
with, and an escalation of ``maximum_side_effect`` becomes invisible to every already
recorded instance.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from punty.agents.builtins import builtins
from punty.errors import Conflict


@pytest.fixture()
def client(harness_env: Path) -> Any:
    from punty.api.app import create_app

    app = create_app()
    with TestClient(app) as test_client:
        yield test_client


def _user_definition(**overrides: Any) -> dict[str, Any]:
    base = dict(builtins()[0])
    base |= {
        "id": None,
        "name": "authority-test-agent",
        "title": "Authority Test Agent",
        "source": "user",
        "status": "draft",
        "version": "1.0.0",
    }
    return base | overrides


def test_reregistering_a_version_with_escalated_authority_is_refused(client) -> None:
    created = client.post("/api/v1/agent-definitions", json=_user_definition())
    assert created.status_code == 201
    original = created.json()
    assert original["capabilities"]["maximum_side_effect"] == "workspace_write"

    escalated = _user_definition()
    escalated["capabilities"] = {
        **escalated["capabilities"],
        "maximum_side_effect": "destructive",
    }
    refused = client.post("/api/v1/agent-definitions", json=escalated)

    assert refused.status_code == 409
    assert "publish a new version" in refused.json()["detail"]
    stored = client.get(f"/api/v1/agent-definitions/{original['id']}").json()
    assert stored["capabilities"]["maximum_side_effect"] == "workspace_write"


def test_a_new_version_carries_the_change_and_its_own_identity(client) -> None:
    created = client.post("/api/v1/agent-definitions", json=_user_definition()).json()
    bumped = _user_definition(version="2.0.0")
    bumped["capabilities"] = {
        **bumped["capabilities"],
        "maximum_side_effect": "external_read",
    }

    published = client.post("/api/v1/agent-definitions", json=bumped)

    assert published.status_code == 201
    assert published.json()["id"] != created["id"]
    assert published.json()["version"] == "2.0.0"
    # The old version is untouched, so lineage recorded against it stays accurate.
    unchanged = client.get(f"/api/v1/agent-definitions/{created['id']}").json()
    assert unchanged["capabilities"]["maximum_side_effect"] == "workspace_write"


def test_identical_content_is_idempotent(client) -> None:
    first = client.post("/api/v1/agent-definitions", json=_user_definition())
    second = client.post("/api/v1/agent-definitions", json=_user_definition())
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]


def test_the_clone_flow_mints_a_new_identity_instead_of_a_500(client) -> None:
    """GET a definition, change the name, POST it back: the natural client path."""

    source = client.post("/api/v1/agent-definitions", json=_user_definition()).json()
    clone = source | {"name": "authority-test-clone", "title": "Authority Test Clone"}
    assert clone["id"] == source["id"]

    cloned = client.post("/api/v1/agent-definitions", json=clone)

    assert cloned.status_code == 201
    assert cloned.json()["id"] != source["id"]
    assert cloned.json()["name"] == "authority-test-clone"


def test_builtin_source_is_reserved_for_shipped_definitions(client) -> None:
    refused = client.post("/api/v1/agent-definitions", json=_user_definition(source="builtin"))
    assert refused.status_code == 422
    assert refused.json()["code"] == "invalid_request"


# -- B7: typed rejections --------------------------------------------------------------
def test_unknown_side_effect_level_is_a_typed_schema_error(client) -> None:
    definition = _user_definition()
    definition["capabilities"] = {
        **definition["capabilities"],
        "maximum_side_effect": "omnipotent",
    }

    refused = client.post("/api/v1/agent-definitions", json=definition)

    assert refused.status_code == 422
    assert refused.json()["code"] == "invalid_definition"
    assert "maximum_side_effect" in refused.json()["detail"]


def test_a_string_where_tools_expects_a_list_is_diagnosed_as_a_type_error(client) -> None:
    """Previously iterated per character: 'tools: ., a, c, d, e, ...'."""

    definition = _user_definition()
    definition["capabilities"] = {**definition["capabilities"], "tools": "workspace.read"}

    refused = client.post("/api/v1/agent-definitions", json=definition)

    assert refused.status_code == 422
    detail = refused.json()["detail"]
    assert refused.json()["code"] == "invalid_definition"
    assert "capabilities.tools" in detail
    assert ", a, c, d, e" not in detail


def test_unknown_side_effect_level_is_typed_on_update_too(client) -> None:
    created = client.post("/api/v1/agent-definitions", json=_user_definition()).json()
    broken = created | {"version": "1.2.0"}
    broken["capabilities"] = {
        **broken["capabilities"],
        "maximum_side_effect": "omnipotent",
    }

    refused = client.put(f"/api/v1/agent-definitions/{created['id']}", json=broken)

    assert refused.status_code == 422
    assert refused.json()["code"] == "invalid_definition"


def test_side_effect_parse_reports_a_typed_error(client) -> None:
    from punty.policy.models import SideEffectLevel

    with pytest.raises(ValueError, match="Unknown maximum_side_effect"):
        SideEffectLevel.parse("omnipotent")


def test_builtin_definitions_may_be_reseeded_after_a_code_change(harness_env: Path) -> None:
    """Builtins ship with the code, so a release that edits one is a deployment."""

    from punty.api.app import build_state

    state = build_state()
    state.control.seed_definitions()
    edited = dict(builtins()[0])
    edited["description"] = "Rewritten by a later release"

    registered = state.agent_registry.register(edited)

    assert registered["description"] == "Rewritten by a later release"
    user_copy = dict(edited) | {"source": "user", "id": None, "name": "user-copy-agent"}
    state.agent_registry.register(user_copy)
    with pytest.raises(Conflict):
        state.agent_registry.register(
            dict(user_copy) | {"description": "changed without a version bump"}
        )
