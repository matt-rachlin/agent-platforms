from __future__ import annotations

from fastapi.testclient import TestClient


def test_system_capabilities_report_real_bootstrap_flags(harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        response = client.get("/api/v1/system/capabilities")
        assert response.status_code == 200
        features = response.json()["features"]
        assert features["canonical_events"] is True
        assert features["dynamic_agents"] is True
        assert features["native_tool_executor"] is True
        assert features["durable_local_agent_messages"] is True
        assert features["podman_executor_configured"] is False
        health = client.get("/api/v1/models/health")
        assert health.status_code == 200
        assert any(item["provider"] == "fake" and item["healthy"] for item in health.json())
