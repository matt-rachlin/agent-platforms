"""A recoverable data condition must not make the control plane unbootable.

Hydrating built-in Skills is deployment configuration. It used to raise Conflict
straight out of ``build_state`` when an existing definition occupied a built-in's
stable id with a different identity, so one shadowed Skill took the whole service
down with no remedy short of database surgery. Reproduced during the production
hardening review against a populated database.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from punty.errors import Conflict
from punty.skills import composition


def test_a_colliding_builtin_identity_does_not_stop_startup(
    harness_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from punty.api.app import build_state

    def occupied(repository, compiler):  # noqa: ANN001 - patched stand-in
        raise Conflict("built-in Skill identity 'skill_focused_test' is occupied")

    monkeypatch.setattr(composition, "install_builtin_skills", occupied)

    state = build_state()

    assert state.skill_platform.degraded_builtins, (
        "the collision was swallowed; it must be reported, not merely survived"
    )
    assert "occupied" in state.skill_platform.degraded_builtins[0]


def test_the_degradation_is_visible_in_health(harness_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serving without a built-in is only acceptable if an operator can see it."""

    from punty.api.app import create_app

    def occupied(repository, compiler):  # noqa: ANN001 - patched stand-in
        raise Conflict("built-in Skill identity 'skill_focused_test' is occupied")

    monkeypatch.setattr(composition, "install_builtin_skills", occupied)

    with TestClient(create_app()) as client:
        payload = client.get("/api/v1/health").json()

    assert payload["status"] == "ok"
    assert payload["degraded_builtin_skills"], "degradation absent from health"
    assert "occupied" in payload["degraded_builtin_skills"][0]


def test_a_healthy_deployment_reports_no_degradation(harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        payload = client.get("/api/v1/health").json()

    assert payload["degraded_builtin_skills"] == []
    # The store executor is the boundary that keeps queries off the event loop;
    # its absence would mean store calls had silently gone back on the loop.
    assert payload["store_executor"]["configured_max_workers"] >= 1


def test_the_single_instance_constraint_is_advertised(harness_env) -> None:
    """Sessions and the event hub are process-local.

    A second replica would reject the first's sessions and miss its events, and
    the symptom is a transcript with holes rather than an error. Advertising the
    constraint lets a deployment detect the mistake from outside.
    """

    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        assert client.get("/api/v1/health").json()["single_instance"] is True
