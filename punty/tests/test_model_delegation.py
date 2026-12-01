from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.domain import RunCreate, WorkspaceCreate
from punty.errors import PolicyDenied
from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelToolCall,
)
from punty.tools.models import ToolRequest


def _spawn_spec(index: int, *, base_template: str = "interface-architect") -> dict[str, Any]:
    return {
        "name": f"researcher-{index}",
        "title": f"Researcher {index}",
        "purpose": f"Investigate bounded topic {index}.",
        "base_template": base_template,
        "instructions": f"Complete delegated topic {index} and report evidence.",
        "task": {
            "title": f"Investigate topic {index}",
            "instructions": f"Return the verified result for topic {index}.",
        },
        "requested_tools": ["workspace.write"],
        "requested_side_effect": "workspace_write",
        "requested_network": False,
    }


class DelegatingProvider(ModelProvider):
    name = "delegation-test"

    def __init__(
        self,
        spawn_specs: list[dict[str, Any]],
        *,
        child_uses_tool: bool = True,
        child_delay: float = 0.025,
    ) -> None:
        self.spawn_specs = spawn_specs
        self.child_uses_tool = child_uses_tool
        self.child_delay = child_delay
        self.requests: list[tuple[str, ModelRequest]] = []
        self.root_tool_messages: list[dict[str, Any]] = []
        self.active_children = 0
        self.max_active_children = 0

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        self.requests.append((entry.model, request))
        if request.metadata.get("delegated_by"):
            self.active_children += 1
            self.max_active_children = max(self.max_active_children, self.active_children)
            try:
                await asyncio.sleep(self.child_delay)
            finally:
                self.active_children -= 1
            has_tool_result = any(message.role == "tool" for message in request.messages)
            if self.child_uses_tool and not has_tool_result:
                return ModelResponse(
                    request_id=request.request_id,
                    provider=self.name,
                    model=entry.model,
                    content="I will record evidence before reporting.",
                    finish_reason="tool_calls",
                    tool_calls=[
                        ModelToolCall(
                            id=f"write-{request.agent_instance_id}",
                            name="workspace.write",
                            arguments={
                                "path": "delegation-evidence.txt",
                                "content": f"evidence from {request.agent_instance_id}\n",
                            },
                        )
                    ],
                )
            task_text = next(
                message.content for message in reversed(request.messages) if message.role == "user"
            )
            return ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=entry.model,
                content=f"verified:{task_text}",
            )

        tool_messages = [message for message in request.messages if message.role == "tool"]
        if not tool_messages:
            return ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=entry.model,
                content="Delegating explicit bounded tasks.",
                finish_reason="tool_calls",
                tool_calls=[
                    ModelToolCall(
                        id=f"delegate-{index}",
                        name="agent.spawn",
                        arguments=spec,
                    )
                    for index, spec in enumerate(self.spawn_specs, start=1)
                ],
            )

        self.root_tool_messages = [json.loads(message.content) for message in tool_messages]
        child_contents: list[str] = []
        for payload in self.root_tool_messages:
            outcome = payload.get("outcome")
            result = outcome.get("result") if isinstance(outcome, dict) else None
            structured = result.get("structured_value") if isinstance(result, dict) else None
            delegation_result = (
                structured.get("delegation_result") if isinstance(structured, dict) else None
            )
            if (
                isinstance(delegation_result, dict)
                and delegation_result.get("status") == "completed"
            ):
                child_contents.append(str(delegation_result["content"]))
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content="SYNTHESIZED:" + " | ".join(child_contents),
        )

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True}


def _register_route(
    state: Any,
    provider: DelegatingProvider,
    model: str,
    *,
    profiles: set[str] | None = None,
    reasoning_efforts: list[str] | None = None,
) -> None:
    state.models.register_provider(provider)
    capabilities = {"tools"}
    metadata: dict[str, Any] = {}
    if reasoning_efforts is not None:
        capabilities.add("reasoning")
        metadata = {
            "reasoning_control": "test_native",
            "reasoning_efforts": reasoning_efforts,
        }
    state.models.register_model(
        ModelCatalogEntry(
            provider=provider.name,
            model=model,
            profiles=profiles
            or {
                "logical/general",
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
            },
            capabilities=capabilities,
            context_tokens=128_000,
            priority=0,
            metadata=metadata,
        )
    )


async def _new_run(state: Any, name: str, selection: str = "delegation-test:root") -> Any:
    state.control.seed_definitions()
    workspace = await state.control.create_workspace(WorkspaceCreate(name=name))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title=name, model_profile="logical/reasoning-large"),
    )
    return state.store.update_run_model_profile(run.id, run.model_profile, selection)


def _events(state: Any, run_id: str, kind: str) -> list[Any]:
    return [event for event in state.journal.list(run_id, limit=10_000) if event.event_kind == kind]


async def test_execute_delegates_real_concurrent_children_and_synthesizes(state) -> None:
    provider = DelegatingProvider([_spawn_spec(1), _spawn_spec(2)])
    _register_route(state, provider, "root")
    run = await _new_run(state, "causal-delegation")

    await state.runtime.process_message(
        run.id, "Investigate two topics in parallel and synthesize them.", "execute"
    )

    agents = state.store.list_agent_instances(run.id)
    children = [agent for agent in agents if agent.parent_agent_instance_id is not None]
    assert len(children) == 2
    assert all(agent.state.value == "completed" for agent in children)
    tasks = state.store.list_tasks(run.id)
    assert [task.title for task in tasks] == ["Investigate topic 1", "Investigate topic 2"]
    assert all(task.state.value == "completed" for task in tasks)
    assert provider.max_active_children >= 2

    messages = state.store.list_agent_messages(run.id)
    assert [message.message_type for message in messages].count("delegate") == 2
    assert [message.message_type for message in messages].count("reply") == 2
    assert len(provider.root_tool_messages) == 2
    assert [
        payload["outcome"]["result"]["structured_value"]["delegation"]["task"]["title"]
        for payload in provider.root_tool_messages
    ] == ["Investigate topic 1", "Investigate topic 2"]

    final_messages = [
        event.payload["content"]
        for event in _events(state, run.id, "agent.message_sent")
        if event.actor.id == agents[0].id
        and event.payload.get("content", "").startswith("SYNTHESIZED:")
    ]
    assert len(final_messages) == 1
    assert "verified:Return the verified result for topic 1." in final_messages[0]
    assert "verified:Return the verified result for topic 2." in final_messages[0]

    child_ids = {child.id for child in children}
    authorized_writes = [
        event
        for event in _events(state, run.id, "tool.authorized")
        if event.agent_instance_id in child_ids and event.payload.get("tool") == "workspace.write"
    ]
    assert len(authorized_writes) == 2
    assert len(_events(state, run.id, "execution.completed")) >= 4
    teams = state.store.list_team_instances(run.id)
    assert len(teams) == 1 and teams[0].state.value == "completed"


async def test_child_exact_model_override_wins_and_incompatible_reasoning_uses_auto(
    state,
) -> None:
    provider = DelegatingProvider(
        [_spawn_spec(1, base_template="pinned-delegated-agent")],
        child_uses_tool=False,
    )
    _register_route(state, provider, "root", reasoning_efforts=["low"])
    _register_route(
        state,
        provider,
        "child",
        profiles={"logical/reasoning-medium"},
        reasoning_efforts=["high"],
    )
    pinned = builtins()[1]
    pinned["name"] = "pinned-delegated-agent"
    pinned["title"] = "Pinned Delegated Agent"
    pinned["source"] = "user"
    pinned["model_policy"]["model_selection"] = "delegation-test:child"
    state.agent_registry.register(pinned)
    run = await _new_run(state, "model-precedence")

    await state.runtime.process_message(
        run.id,
        "Delegate once using the pinned child and synthesize.",
        "execute",
        reasoning_effort="low",
    )

    child_requests = [
        request
        for model, request in provider.requests
        if request.metadata.get("delegated_by") and model == "child"
    ]
    root_requests = [
        request
        for model, request in provider.requests
        if not request.metadata.get("delegated_by") and model == "root"
    ]
    assert len(child_requests) == 1
    assert len(root_requests) == 2
    assert {request.reasoning_effort for request in root_requests} == {"low"}
    assert child_requests[0].reasoning_effort is None
    assert (
        child_requests[0].metadata["reasoning_effort_source"]
        == "provider_auto_incompatible_child_route"
    )
    assert child_requests[0].metadata["model_selection_source"] == "agent"


async def test_large_delegated_prompt_returns_bounded_valid_synthesis_payload(state) -> None:
    spec = _spawn_spec(1)
    spec["task"]["instructions"] = "x" * 50_000
    provider = DelegatingProvider([spec], child_uses_tool=False)
    _register_route(state, provider, "root")
    run = await _new_run(state, "bounded-delegation-result")

    await state.runtime.process_message(run.id, "Delegate the large task.", "execute")

    delegation_result = provider.root_tool_messages[0]["outcome"]["result"]["structured_value"][
        "delegation_result"
    ]
    assert delegation_result["status"] == "completed"
    assert len(delegation_result["content"]) == 24_000
    assert "envelope" not in provider.root_tool_messages[0]["outcome"]


@pytest.mark.parametrize("mode", ["plan", "review"])
async def test_non_execute_modes_never_expose_or_run_agent_spawn(state, mode: str) -> None:
    provider = DelegatingProvider([_spawn_spec(1)], child_uses_tool=False)
    _register_route(state, provider, "root")
    run = await _new_run(state, f"no-delegation-{mode}")

    await state.runtime.process_message(run.id, "Propose delegating this work.", mode)

    first_request = provider.requests[0][1]
    exposed_names = {tool["function"]["name"] for tool in first_request.tools}
    assert "agent.spawn" not in exposed_names
    assert state.store.list_tasks(run.id) == []
    assert len(state.store.list_agent_instances(run.id)) == 1


async def test_parent_child_limit_refuses_ninth_model_delegation(state) -> None:
    provider = DelegatingProvider(
        [_spawn_spec(index) for index in range(1, 10)],
        child_uses_tool=False,
    )
    _register_route(state, provider, "root")
    run = await _new_run(state, "bounded-delegation")

    await state.runtime.process_message(run.id, "Delegate nine independent tasks.", "execute")

    children = [
        agent
        for agent in state.store.list_agent_instances(run.id)
        if agent.parent_agent_instance_id is not None
    ]
    assert len(children) == 8
    assert len(state.store.list_tasks(run.id)) == 8
    assert _events(state, run.id, "agent.rejected")
    assert provider.root_tool_messages[-1]["outcome"]["result"]["status"] == "failed"
    assert "envelope" not in provider.root_tool_messages[-1]["outcome"]
    assert provider.max_active_children <= 4
    assert provider.max_active_children >= 2


async def test_tool_broker_rejects_cross_run_agent_identity(state) -> None:
    first = await _new_run(state, "cross-run-one")
    second = await _new_run(state, "cross-run-two")
    first_root = await state.runtime._ensure_root(first.id, "corr-first")
    await state.runtime._ensure_root(second.id, "corr-second")

    with pytest.raises(PolicyDenied, match="outside the current run"):
        await state.tool_broker.invoke(
            ToolRequest(
                tool_call_id="toolcall_cross_run",
                workspace_id=second.workspace_id,
                run_id=second.id,
                agent_instance_id=first_root.instance.id,
                tool_name="task.list",
                arguments={},
                correlation_id="corr-cross-run",
            ),
            first_root.grants,
        )


async def test_langgraph_execute_uses_same_generic_delegation_path(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("langgraph")
    pytest.importorskip("langgraph.checkpoint.sqlite.aio")
    monkeypatch.setenv("PUNTY_RUNTIME", "langgraph")
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    graph_state = build_state()
    provider = DelegatingProvider([_spawn_spec(1)], child_uses_tool=False)
    _register_route(graph_state, provider, "root")
    run = await _new_run(graph_state, "graph-generic-delegation")
    try:
        await graph_state.runtime.process_message(
            run.id, "Delegate a real specialist task and synthesize it.", "execute"
        )
        children = [
            agent
            for agent in graph_state.store.list_agent_instances(run.id)
            if agent.parent_agent_instance_id is not None
        ]
        assert len(children) == 1
        assert graph_state.store.list_tasks(run.id)[0].state.value == "completed"
        assert (
            provider.root_tool_messages[0]["outcome"]["result"]["structured_value"][
                "delegation_result"
            ]["status"]
            == "completed"
        )
    finally:
        await graph_state.runtime.close()
