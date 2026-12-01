import time

from fastapi.testclient import TestClient


def test_event_contract_and_message_idempotency(harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        contract_response = client.get("/api/v1/system/event-contract")
        assert contract_response.status_code == 200
        contract = contract_response.json()
        assert contract["api_version"] == "v1"
        assert contract["envelope_version"] == 1
        # v3 added run.updated and the schedule.* group so that repointing a run's
        # model route and pausing/archiving a schedule leave an audit trail.
        assert contract["vocabulary_schema_version"] == 3
        assert contract["vocabulary_closed"] is True
        assert contract["event_kinds"] == sorted(contract["event_kinds"])
        assert {
            "workspace.trust_requested",
            "skill.invocation_completed",
            "hook.decision_recorded",
            "git.worktree_allocated",
            "git.integration_promoted",
        } <= set(contract["event_kinds"])
        assert contract["cursor"] == {
            "field": "sequence",
            "scope": "run",
            "initial_value": 0,
            "snapshot_page_size": 1000,
            "sse_query_parameter": "after_sequence",
            "last_event_id_is_cursor": False,
            # Snapshot truncation is discoverable rather than silent.
            "snapshot_limit_parameter": "limit",
            "snapshot_max_page_size": 1000,
            "snapshot_limit_header": "X-Snapshot-Limit",
            "snapshot_count_header": "X-Snapshot-Count",
            "snapshot_has_more_header": "X-Snapshot-Has-More",
            "snapshot_next_cursor_header": "X-Snapshot-Next-Cursor",
        }

        workspace = client.post("/api/v1/workspaces", json={"name": "idempotency"}).json()
        run = client.post(
            f"/api/v1/workspaces/{workspace['id']}/runs",
            json={"title": "Retry-safe messages"},
        ).json()
        body = {"content": "execute this only once", "mode": "execute"}
        headers = {"Idempotency-Key": "desktop-command-0001"}
        first = client.post(f"/api/v1/runs/{run['id']}/messages", json=body, headers=headers)
        second = client.post(f"/api/v1/runs/{run['id']}/messages", json=body, headers=headers)
        assert first.status_code == second.status_code == 202
        assert first.json() == second.json()

        conflict = client.post(
            f"/api/v1/runs/{run['id']}/messages",
            json={"content": "a different command", "mode": "execute"},
            headers=headers,
        )
        assert conflict.status_code == 409
        assert conflict.json()["code"] == "conflict"

        for _ in range(60):
            events = client.get(f"/api/v1/runs/{run['id']}/events/snapshot").json()
            if any(event["event_kind"] == "turn.completed" for event in events):
                break
            time.sleep(0.05)
        assert sum(event["event_kind"] == "turn.started" for event in events) == 1


async def test_workspace_knowledge_base_attach_detach_contract(state) -> None:
    from punty.api.app import create_app
    from punty.api.routers.core import (
        create_knowledge_base,
        get_knowledge_base,
        list_knowledge_bases,
        update_knowledge_base,
    )
    from punty.domain import KnowledgeBaseCreate, KnowledgeBaseUpdate

    workspace = state.store.create_workspace(
        "kb-test", str(state.settings.workspace_root / "kb-test")
    )
    knowledge_base = await create_knowledge_base(
        workspace.id,
        KnowledgeBaseCreate(
            name="Project decisions",
            permissions=["read", "write"],
            retrieval={"limit": 12},
        ),
        state,
    )
    assert knowledge_base["attached"] is True
    assert knowledge_base["retrieval"] == {"limit": 12}
    listed = list_knowledge_bases(workspace.id, state)
    assert [item["id"] for item in listed] == [knowledge_base["id"]]
    assert get_knowledge_base(knowledge_base["id"], state)["id"] == knowledge_base["id"]
    detached = await update_knowledge_base(
        knowledge_base["id"], KnowledgeBaseUpdate(attached=False), state
    )
    assert detached["attached"] is False
    reattached = await update_knowledge_base(
        knowledge_base["id"],
        KnowledgeBaseUpdate(attached=True, memory_write_mode="accepted", reindex=True),
        state,
    )
    assert reattached["attached"] is True
    assert reattached["memory_write_mode"] == "accepted"
    paths = create_app().openapi()["paths"]
    assert "/api/v1/workspaces/{workspace_id}/knowledge-bases" in paths
    assert "/api/v1/knowledge-bases/{knowledge_base_id}" in paths


def test_api_and_static_workbench(harness_env) -> None:
    from punty.api.app import create_app

    with TestClient(create_app()) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        refused_root = client.post(
            "/api/v1/workspaces", json={"name": "host-escape", "root_path": "/etc"}
        )
        assert refused_root.status_code == 403
        assert "PUNTY_WORKSPACE_ALLOWED_ROOTS" in refused_root.json()["detail"]
        workspace = client.post("/api/v1/workspaces", json={"name": "api-test"}).json()
        renamed_workspace = client.patch(
            f"/api/v1/workspaces/{workspace['id']}", json={"name": "api-test-renamed"}
        )
        assert renamed_workspace.status_code == 200
        assert renamed_workspace.json()["name"] == "api-test-renamed"
        run = client.post(
            f"/api/v1/workspaces/{workspace['id']}/runs", json={"title": "API run"}
        ).json()
        reply = client.post(
            f"/api/v1/runs/{run['id']}/messages",
            json={"content": "test the vertical slice", "mode": "execute"},
        )
        assert reply.status_code == 202
        for _ in range(60):
            events = client.get(f"/api/v1/runs/{run['id']}/events/snapshot").json()
            if any(event["event_kind"] == "turn.completed" for event in events):
                break
            time.sleep(0.05)
        assert any(event["event_kind"] == "agent.instance_created" for event in events)
        assert client.get(f"/api/v1/runs/{run['id']}/event-chain/verify").json()["valid"] is True
        # Every API-backed production-workbench section has a live contract. These checks
        # prevent the navigation shell from quietly regressing into decorative placeholders.
        assert client.get("/api/v1/system/capabilities").status_code == 200
        assert client.get("/api/v1/models").status_code == 200
        providers = client.get("/api/v1/model-providers")
        assert providers.status_code == 200
        assert {item["id"] for item in providers.json()} >= {
            "ollama",
            "ollama-cloud",
            "openrouter",
            "openai",
            "anthropic",
            "bedrock_converse",
        }
        registered_model = client.post(
            "/api/v1/models",
            json={
                "provider": "fake",
                "model": "operator-test",
                "profiles": ["logical/general"],
                "capabilities": ["tools"],
                "context_tokens": 8192,
                "local": True,
            },
        )
        assert registered_model.status_code == 201
        assert client.get("/api/v1/tools").status_code == 200
        tool = client.get("/api/v1/tools").json()[0]
        toggled = client.patch(f"/api/v1/tools/{tool['name']}", json={"enabled": False})
        assert toggled.status_code == 200 and toggled.json()["enabled"] is False
        restored = client.patch(f"/api/v1/tools/{tool['name']}", json={"enabled": True})
        assert restored.status_code == 200 and restored.json()["enabled"] is True
        assert client.get(f"/api/v1/runs/{run['id']}/tasks").status_code == 200
        managed_task = client.post(
            f"/api/v1/runs/{run['id']}/tasks",
            json={"title": "Managed task", "description": "Created from management API"},
        )
        assert managed_task.status_code == 201
        completed_task = client.patch(
            f"/api/v1/tasks/{managed_task.json()['id']}", json={"state": "completed"}
        )
        assert completed_task.status_code == 200 and completed_task.json()["state"] == "completed"
        assert client.get(f"/api/v1/runs/{run['id']}/agents").status_code == 200
        assert client.get(f"/api/v1/runs/{run['id']}/contexts").status_code == 200
        assert client.get(f"/api/v1/runs/{run['id']}/executions").status_code == 200
        assert client.get(f"/api/v1/workspaces/{workspace['id']}/files").status_code == 200
        assert client.get(f"/api/v1/workspaces/{workspace['id']}/artifacts").status_code == 200
        updated = client.patch(
            f"/api/v1/runs/{run['id']}",
            json={"model_profile": "logical/general", "model_selection": "fake:demo-reasoning"},
        )
        assert updated.status_code == 200
        assert updated.json()["model_profile"] == "logical/general"
        assert updated.json()["model_selection"] == "fake:demo-reasoning"
        agent_route = client.post(
            "/api/v1/models",
            json={
                "provider": "fake",
                "model": "agent-policy",
                "profiles": [
                    "logical/reasoning-large",
                    "logical/reasoning-medium",
                    "logical/coding-large",
                    "logical/general",
                ],
                "capabilities": ["tools", "structured_output"],
                "context_tokens": 128000,
            },
        )
        assert agent_route.status_code == 201
        definitions = client.get("/api/v1/agent-definitions").json()
        source = definitions[0]
        clone = source | {
            "id": None,
            "name": "api-managed-agent",
            "title": "API Managed Agent",
            "source": "user",
            "status": "draft",
            "model_policy": {
                **source["model_policy"],
                "model_selection": "fake:agent-policy",
            },
        }
        created_definition = client.post("/api/v1/agent-definitions", json=clone)
        assert created_definition.status_code == 201
        assert created_definition.json()["model_policy"]["model_selection"] == "fake:agent-policy"
        definition_id = created_definition.json()["id"]
        edited = created_definition.json() | {"description": "Edited through the management API"}
        # A version pins content: editing 1.0.0 in place would silently change what
        # every already-recorded instance's definition_version points at.
        in_place = client.put(f"/api/v1/agent-definitions/{definition_id}", json=edited)
        assert in_place.status_code == 409
        published = client.put(
            f"/api/v1/agent-definitions/{definition_id}",
            json=edited | {"version": "1.1.0"},
        )
        assert published.status_code == 200
        assert published.json()["version"] == "1.1.0"
        assert published.json()["id"] != definition_id
        # Retiring is a lifecycle transition, not a content change, so it needs no bump.
        retired = client.delete(f"/api/v1/agent-definitions/{definition_id}")
        assert retired.status_code == 200 and retired.json()["status"] == "retired"
        written = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "managed/notes.txt", "content": "created in Files"},
        )
        assert written.status_code == 200
        oversized = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "managed/too-large.txt", "content": "x" * 2_000_001},
        )
        assert oversized.status_code == 413
        assert (
            client.get(
                f"/api/v1/workspaces/{workspace['id']}/file", params={"path": "managed/notes.txt"}
            ).json()["content"]
            == "created in Files"
        )
        assert (
            client.delete(
                f"/api/v1/workspaces/{workspace['id']}/file", params={"path": "managed/notes.txt"}
            ).json()["deleted"]
            is True
        )
        memory = client.post(
            f"/api/v1/workspaces/{workspace['id']}/memory",
            json={"content": "Durable managed memory", "namespace": "project", "kind": "semantic"},
        )
        assert memory.status_code == 201
        memory_id = memory.json()["id"]
        listed_memories = client.get(f"/api/v1/workspaces/{workspace['id']}/memory").json()
        assert any(item["id"] == memory_id for item in listed_memories)
        updated_memory = client.put(
            f"/api/v1/memory/{memory_id}",
            json={
                "content": "Edited durable memory",
                "namespace": "project",
                "kind": "preference",
                "state": "accepted",
            },
        )
        assert updated_memory.json()["state"] == "accepted"
        assert client.delete(f"/api/v1/memory/{memory_id}").status_code == 200
        artifact = client.post(
            f"/api/v1/workspaces/{workspace['id']}/artifacts",
            json={
                "run_id": run["id"],
                "name": "managed.html",
                "media_type": "text/html",
                "content": "<h1>managed artifact</h1>",
            },
        )
        assert artifact.status_code == 201
        preview = client.get(f"/api/v1/artifacts/{artifact.json()['id']}/preview")
        assert preview.status_code == 200
        assert "<h1>managed artifact</h1>" in preview.text
        assert "window.punty" in preview.text
        assert "sandbox" in preview.headers["content-security-policy"]
        assert preview.headers["x-content-type-options"] == "nosniff"
        preserved_file = client.put(
            f"/api/v1/workspaces/{workspace['id']}/file",
            json={"path": "preserved.txt", "content": "archive keeps this"},
        )
        assert preserved_file.status_code == 200
        archived = client.patch(f"/api/v1/workspaces/{workspace['id']}", json={"state": "archived"})
        assert archived.status_code == 200 and archived.json()["state"] == "archived"
        assert (
            client.get(
                f"/api/v1/workspaces/{workspace['id']}/file",
                params={"path": "preserved.txt"},
            ).json()["content"]
            == "archive keeps this"
        )
        assert (
            client.put(
                f"/api/v1/workspaces/{workspace['id']}/file",
                json={"path": "preserved.txt", "content": "mutated"},
            ).status_code
            == 409
        )
        assert (
            client.delete(
                f"/api/v1/workspaces/{workspace['id']}/file",
                params={"path": "preserved.txt"},
            ).status_code
            == 409
        )
        assert client.get(f"/api/v1/workspaces/{workspace['id']}/archive").status_code == 200
        refused = client.post(
            f"/api/v1/workspaces/{workspace['id']}/runs", json={"title": "Not allowed"}
        )
        assert refused.status_code == 422
        restored = client.patch(f"/api/v1/workspaces/{workspace['id']}", json={"state": "active"})
        assert restored.status_code == 200 and restored.json()["state"] == "active"
        assert client.get("/").status_code == 200
