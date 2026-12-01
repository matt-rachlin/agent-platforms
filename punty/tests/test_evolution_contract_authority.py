from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from punty.api.app import create_app
from punty.api.routers.hooks import _cached, _remember
from punty.domain import CommandEnvelope
from punty.errors import Conflict
from punty.events.vocabulary import EventVocabulary
from punty.hooks.models import HookInvocationContext

EVOLUTION_EVENT_KINDS = {
    "skill.definition_created",
    "skill.version_created",
    "skill.enabled",
    "skill.disabled",
    "skill.deprecated",
    "skill.deleted",
    "skill.resolution_requested",
    "skill.resolved",
    "skill.resolution_failed",
    "skill.invocation_requested",
    "skill.invocation_resolved",
    "skill.invocation_validated",
    "skill.invocation_context_built",
    "skill.invocation_authorized",
    "skill.invocation_approval_required",
    "skill.invocation_denied",
    "skill.invocation_started",
    "skill.invocation_completed",
    "skill.invocation_failed",
    "skill.invocation_cancelled",
    "skill.invocation_timed_out",
    "skill.evaluation_completed",
    "hook.definition_created",
    "hook.version_created",
    "hook.enabled",
    "hook.disabled",
    "hook.deprecated",
    "hook.invocation_requested",
    "hook.invocation_started",
    "hook.invocation_completed",
    "hook.invocation_failed",
    "hook.decision_recorded",
    "hook.patch_proposed",
    "hook.patch_applied",
    "hook.approval_required",
    "hook.cycle_rejected",
}


def _foreign_keys(state: Any, table: str) -> set[tuple[str, str, str, str]]:
    with state.store.read_connection() as connection:
        rows = state.store.fetchall(connection, f"PRAGMA foreign_key_list({table})")
    return {(row["from"], row["table"], row["to"], row["on_delete"]) for row in rows}


def test_all_declared_skills_and_hooks_events_are_in_closed_vocabulary() -> None:
    vocabulary = EventVocabulary(Path("schemas/event-vocabulary.json"))

    assert vocabulary.closed
    assert vocabulary.kinds >= EVOLUTION_EVENT_KINDS


def test_sqlite_evolution_foreign_keys_pin_authority_and_history(state: Any) -> None:
    assert {
        ("skill_id", "skill_definitions", "id", "RESTRICT"),
        ("skill_version_id", "skill_versions", "id", "RESTRICT"),
        ("workspace_id", "workspaces", "id", "NO ACTION"),
        ("run_id", "runs", "id", "SET NULL"),
        ("agent_instance_id", "agent_instances", "id", "SET NULL"),
        ("approval_id", "approvals", "id", "SET NULL"),
    } <= _foreign_keys(state, "skill_invocations")
    assert {
        ("hook_id", "hook_definitions", "id", "RESTRICT"),
        ("hook_version_id", "hook_versions", "id", "RESTRICT"),
        ("workspace_id", "workspaces", "id", "NO ACTION"),
        ("run_id", "runs", "id", "SET NULL"),
        ("approval_id", "approvals", "id", "SET NULL"),
    } <= _foreign_keys(state, "hook_invocations")


def test_live_hook_mutations_expose_idempotency_and_typed_request_contracts() -> None:
    document = create_app().openapi()
    mutations = [
        ("/api/v1/hooks", "post"),
        ("/api/v1/hooks/{hook_id}/versions", "post"),
        ("/api/v1/hooks/{hook_id}/enable", "post"),
        ("/api/v1/hooks/{hook_id}/disable", "post"),
        ("/api/v1/hooks/{hook_id}", "delete"),
        ("/api/v1/hooks/{hook_id}/test", "post"),
        ("/api/v1/hooks/simulate", "post"),
    ]

    for path, method in mutations:
        operation = document["paths"][path][method]
        assert any(
            parameter["in"] == "header"
            and parameter["name"] == "Idempotency-Key"
            and parameter.get("required") is True
            for parameter in operation.get("parameters", [])
        )
        request_schema = (
            operation.get("requestBody", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema", {})
        )
        assert "$ref" in request_schema


def test_hook_mutation_claim_is_atomic_and_persists_a_command_envelope(
    state: Any,
) -> None:
    workspace = state.store.create_workspace("hook command", "/tmp/hook-command")
    request = HookInvocationContext(
        workspace_id=workspace.id,
        correlation_id="corr_hook_command",
    )
    scope = f"hook.test:hook_command:{workspace.id}"
    key = "hook-command-key"

    assert _cached(state, scope, key, request) is None
    stored = state.store.get_idempotent_response(scope, key)
    assert stored is not None
    command = CommandEnvelope.model_validate(stored["command"])
    assert command.command_type == "hook.test"
    assert command.workspace_id == workspace.id
    assert command.actor.type == "operator"
    with pytest.raises(Conflict, match="in progress|indeterminate"):
        _cached(state, scope, key, request)

    response = _remember(state, scope, key, request, {"decision": "continue"})

    assert response == {"decision": "continue"}
    assert _cached(state, scope, key, request) == response


def test_checked_in_openapi_contains_live_evolution_routes() -> None:
    checked_in = json.loads(Path("docs/implementation/openapi.json").read_text(encoding="utf-8"))
    live = create_app().openapi()

    assert checked_in == live
    assert "/api/v1/hooks" in checked_in["paths"]
    assert "/api/v1/skills" in checked_in["paths"]
