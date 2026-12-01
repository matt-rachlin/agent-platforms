import pytest

from punty.ids import new_id
from punty.models.base import ChatMessage, ModelRequest, ModelRequirements


@pytest.mark.asyncio
async def test_fake_model_route_is_functional(state) -> None:
    workspace = state.store.create_workspace("test", str(state.settings.workspace_root / "test"))
    run = state.store.create_run(
        workspace.id, "test", "root-architect", "logical/reasoning-large", 2.0
    )
    # A model request requires an existing agent instance for attribution.
    from punty.agents.builtins import builtins
    from punty.policy.models import GrantSet

    ceiling = GrantSet(
        tools={t.name for t in state.tool_registry.list()},
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=builtins()[0],
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr",
    )
    request = ModelRequest(
        request_id=new_id("modelreq"),
        workspace_id=workspace.id,
        run_id=run.id,
        agent_instance_id=compiled.instance.id,
        profile="logical/reasoning-large",
        messages=[ChatMessage(role="user", content="build a plan")],
        requirements=ModelRequirements(capabilities={"tools"}, min_context_tokens=32_000),
    )
    response = await state.models.invoke(request, "corr_model")
    assert response.provider == "fake"
    assert response.content
    assert response.usage.total_tokens > 0


def test_exact_model_selection_filters_other_routes(state) -> None:
    request = ModelRequest(
        request_id=new_id("modelreq"),
        workspace_id="ws_test",
        run_id="run_test",
        agent_instance_id="agentinst_test",
        profile="logical/general",
        messages=[ChatMessage(role="user", content="hello")],
        metadata={"model_selection": "fake:demo-reasoning"},
    )
    candidates = state.models.candidates(request)
    assert [(entry.provider, entry.model) for entry, _ in candidates] == [
        ("fake", "demo-reasoning")
    ]
