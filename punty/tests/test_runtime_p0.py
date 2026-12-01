from __future__ import annotations

import pytest

from punty.agents.builtins import builtins
from punty.domain import AgentState, MessageCreate, RunCreate, WorkspaceCreate
from punty.models.base import ModelCatalogEntry, ModelRequest, ModelResponse
from punty.models.providers.fake import FakeModelProvider


class CapturingFakeProvider(FakeModelProvider):
    def __init__(self) -> None:
        self.requests: list[ModelRequest] = []

    async def invoke(self, entry, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        return await super().invoke(entry, request)


@pytest.mark.asyncio
async def test_addressed_agent_uses_its_identity_policy_model_and_accepted_context(state) -> None:
    capture = CapturingFakeProvider()
    state.models.register_provider(capture)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="targeted"))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(title="Targeted", model_profile="logical/general"),
    )
    root = await state.runtime._ensure_root(run.id, "corr_target_root")
    security_definition = next(
        definition for definition in builtins() if definition["name"] == "security-reviewer"
    )
    security_definition.update(
        {
            "id": None,
            "name": "target-reviewer",
            "title": "Target Reviewer",
            "source": "ad_hoc",
        }
    )
    security_definition["capabilities"]["tools"] = ["workspace.list", "workspace.read"]
    security_definition["model_policy"]["model_selection"] = "fake:agent-override"
    state.models.register_model(
        ModelCatalogEntry(
            provider="fake",
            model="agent-override",
            profiles={"logical/reasoning-medium"},
            capabilities={"tools"},
            context_tokens=128_000,
            local=True,
            priority=0,
            metadata={"vram_mib": 0, "privacy_class": "restricted"},
        )
    )
    child = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=security_definition,
        parent_agent_instance_id=root.instance.id,
        workspace_grants=state.runtime._root_grants,
        parent_grants=root.grants,
        operator_grants=state.runtime._root_grants,
        correlation_id="corr_target_child",
    )
    state.store.update_agent_state(child.instance.id, AgentState.RUNNING)
    state.store.update_run_model_profile(run.id, "logical/general", "fake:demo-reasoning")

    accepted = state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        "The routing key is accepted-evidence.",
        ["operator:accepted"],
    )
    state.memory.update(
        accepted["id"],
        content=accepted["content"],
        namespace=accepted["namespace"],
        kind=accepted["kind"],
        state="accepted",
    )
    state.memory.create_candidate(
        workspace.id,
        "workspace",
        "semantic",
        "The routing key is unreviewed-candidate.",
        ["operator:candidate"],
    )

    await state.runtime.process_message(
        run.id,
        "routing key",
        "review",
        addressed_agent_id=child.instance.id,
    )

    request = capture.requests[-1]
    assert request.agent_instance_id == child.instance.id
    assert request.profile == "logical/reasoning-medium"
    assert request.metadata["model_selection"] == "fake:agent-override"
    assert request.metadata["model_selection_source"] == "agent"
    assert "Review changes adversarially" in request.messages[0].content
    assert "Interpret the operator goal" not in request.messages[0].content
    assert {tool["function"]["name"] for tool in request.tools} == {
        "workspace.list",
        "workspace.read",
    }
    rendered_context = "\n".join(message.content for message in request.messages[1:-1])
    assert "accepted-evidence" in rendered_context
    assert "unreviewed-candidate" not in rendered_context
    response_event = next(
        event
        for event in reversed(state.journal.list(run.id))
        if event.event_kind == "agent.message_sent"
    )
    assert response_event.actor.id == child.instance.id
    assert response_event.agent_instance_id == child.instance.id
    assert state.store.list_tasks(run.id) == []
    assert any(
        event.event_kind == "turn.completed" and event.payload["status"] == "reviewed"
        for event in state.journal.list(run.id)
    )


@pytest.mark.asyncio
async def test_cross_run_addressing_is_rejected_before_runtime_submission(state) -> None:
    first_workspace = await state.control.create_workspace(WorkspaceCreate(name="first"))
    second_workspace = await state.control.create_workspace(WorkspaceCreate(name="second"))
    first = await state.control.create_run(first_workspace.id, RunCreate(title="First"))
    second = await state.control.create_run(second_workspace.id, RunCreate(title="Second"))
    foreign_agent = await state.runtime._ensure_root(second.id, "corr_foreign")

    with pytest.raises(ValueError, match="does not belong to this run"):
        await state.control.send_message(
            first.id,
            MessageCreate(
                content="This must not be delivered.",
                mode="discuss",
                addressed_agent_id=foreign_agent.instance.id,
            ),
        )

    before = list(state.journal.list(first.id))
    with pytest.raises(ValueError, match="does not belong to this run"):
        await state.runtime.process_message(
            first.id,
            "This must not start a turn either.",
            "discuss",
            addressed_agent_id=foreign_agent.instance.id,
        )
    assert state.journal.list(first.id) == before
