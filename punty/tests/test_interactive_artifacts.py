from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from punty.artifacts.widgets import (
    WIDGET_MEDIA_TYPE,
    validate_widget_manifest,
    validate_widget_state,
)
from punty.runtime.artifacts import capture_response_artifacts


def _widget_manifest() -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "kind": "choice-grid",
        "title": "Choose a direction",
        "stateSchema": {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["direction"],
            "properties": {
                "direction": {
                    "type": ["string", "null"],
                    "enum": [None, "focused", "exploratory"],
                }
            },
            "additionalProperties": False,
        },
        "initialState": {"direction": None},
        "presentation": {
            "selectionMode": "single",
            "stateKey": "direction",
            "submitLabel": "Send direction",
            "options": [
                {"id": "focused", "label": "Focused"},
                {"id": "exploratory", "label": "Exploratory"},
            ],
        },
    }


@pytest.mark.parametrize(
    "unsafe_schema",
    [
        {"$ref": "https://example.invalid/widget.json"},
        {"$dynamicRef": "file:///etc/passwd"},
        {"$recursiveRef": "data:application/schema+json,%7B%7D"},
        {"$id": "https://example.invalid/base", "type": "object"},
        {"type": "string", "pattern": "^(a+)+$"},
        {"type": "object", "patternProperties": {"^(a+)+$": {"type": "string"}}},
    ],
)
def test_widget_state_schema_rejects_retrieval_and_regex_keywords(
    unsafe_schema: dict[str, object],
) -> None:
    value = _widget_manifest()
    value["stateSchema"] = unsafe_schema

    with pytest.raises(ValueError):
        validate_widget_manifest(value)


def test_widget_state_schema_allows_local_defs_and_revalidates_stored_schema() -> None:
    value = _widget_manifest()
    value["stateSchema"] = {
        "type": "object",
        "$defs": {"direction": {"enum": ["focused", "exploratory"]}},
        "required": ["direction"],
        "properties": {"direction": {"$ref": "#/$defs/direction"}},
        "additionalProperties": False,
    }
    value["initialState"] = {"direction": "focused"}

    validate_widget_manifest(value)
    validate_widget_state(value["stateSchema"], {"direction": "exploratory"})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="local fragment"):
        validate_widget_state({"$dynamicRef": "file:///etc/passwd"}, {})


@pytest.mark.parametrize(
    "schema",
    [
        {"$defs": {"node": {"$ref": "#/$defs/node"}}, "$ref": "#/$defs/node"},
        {
            "$defs": {
                "left": {"$ref": "#/$defs/right"},
                "right": {"$ref": "#/$defs/left"},
            },
            "$ref": "#/$defs/left",
        },
    ],
)
def test_widget_state_schema_rejects_local_reference_cycles(
    schema: dict[str, object],
) -> None:
    value = _widget_manifest()
    value["stateSchema"] = schema

    with pytest.raises(ValueError, match="local reference cycle"):
        validate_widget_manifest(value)
    with pytest.raises(ValueError, match="local reference cycle"):
        validate_widget_state(schema, {})  # type: ignore[arg-type]


def test_widget_state_schema_rejects_exponential_local_reference_expansion() -> None:
    definitions: dict[str, object] = {"level_0": {"type": "string"}}
    for level in range(1, 16):
        reference = {"$ref": f"#/$defs/level_{level - 1}"}
        definitions[f"level_{level}"] = {"anyOf": [reference, dict(reference)]}
    schema: dict[str, object] = {
        "$defs": definitions,
        "$ref": "#/$defs/level_15",
    }
    value = _widget_manifest()
    value["stateSchema"] = schema

    with pytest.raises(ValueError, match="expanded-reference cost"):
        validate_widget_manifest(value)


@pytest.mark.asyncio
async def test_model_widget_capture_rejects_unsafe_state_schema(state) -> None:
    workspace = state.store.create_workspace(
        "unsafe model widget",
        str(state.settings.workspace_root / "unsafe-model-widget"),
    )
    run = state.store.create_run(
        workspace.id,
        "unsafe model widget",
        "root-architect",
        "logical/general",
        1.0,
    )
    value = _widget_manifest()
    value["stateSchema"] = {"$dynamicRef": "file:///etc/passwd"}

    created = await capture_response_artifacts(
        content=f"```widget\n{json.dumps(value)}\n```",
        workspace_id=workspace.id,
        run_id=run.id,
        turn_id="turn_unsafe_widget",
        agent_instance_id="agent_unsafe_widget",
        correlation_id="corr_unsafe_widget",
        artifacts=state.artifacts,
        journal=state.journal,
    )

    assert created == []


def test_interactive_artifact_state_is_validated_versioned_and_committed(harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        workspace = client.post("/api/v1/workspaces", json={"name": "widget-test"}).json()
        run = client.post(
            f"/api/v1/workspaces/{workspace['id']}/runs", json={"title": "Widget run"}
        ).json()
        artifact_response = client.post(
            f"/api/v1/workspaces/{workspace['id']}/artifacts",
            json={
                "run_id": run["id"],
                "name": "direction.widget.json",
                "media_type": WIDGET_MEDIA_TYPE,
                "content": json.dumps(_widget_manifest()),
            },
        )
        assert artifact_response.status_code == 201
        artifact_id = artifact_response.json()["id"]

        initial = client.get(f"/api/v1/artifacts/{artifact_id}/state").json()
        assert initial["revision"] == 0
        assert initial["dirty"] is False

        updated = client.post(
            f"/api/v1/artifacts/{artifact_id}/state",
            json={
                "patch": {"direction": "focused"},
                "interaction": {"type": "control", "control": "direction"},
                "base_revision": 0,
            },
        )
        assert updated.status_code == 200
        assert updated.json()["values"] == {"direction": "focused"}
        assert updated.json()["revision"] == 1
        assert updated.json()["dirty"] is True

        invalid = client.post(
            f"/api/v1/artifacts/{artifact_id}/state",
            json={"patch": {"direction": "not-an-option"}, "base_revision": 1},
        )
        assert invalid.status_code == 422
        assert client.get(f"/api/v1/artifacts/{artifact_id}/state").json()["revision"] == 1

        conflict = client.post(
            f"/api/v1/artifacts/{artifact_id}/state",
            json={"patch": {"direction": "exploratory"}, "base_revision": 0},
        )
        assert conflict.status_code == 409

        forbidden = client.post(
            f"/api/v1/artifacts/{artifact_id}/state",
            json={"patch": {"__proto__": {"polluted": True}}, "base_revision": 1},
        )
        assert forbidden.status_code == 422

        committed = client.post(
            f"/api/v1/artifacts/{artifact_id}/state/commit",
            json={"send_to_agent": False},
        )
        assert committed.status_code == 200
        assert committed.json()["committed_values"] == {"direction": "focused"}
        assert committed.json()["committed_revision"] == 1
        assert committed.json()["dirty"] is False
