"""A delegated child must not overwrite an outcome decided while it was working.

``DelegationCoordinator._execute`` writes the child's task and agent rows from the
snapshot ``_prepare`` took, with the child's whole model and tool loop awaited in
between. Before the store enforced the lifecycle tables those writes silently
rewrote a cancellation as a completion; now they raise ``Conflict``, which escapes
``asyncio.gather`` and fails the *parent's* turn over a race the parent had no part
in.

The interleaving is driven from inside the child's own model call -- the one place
that is guaranteed to be between the snapshot and the write -- so it lands on every
execution rather than when the scheduler happens to cooperate.
"""

from __future__ import annotations

import json
from typing import Any

from punty.domain import AgentState, RunCreate, TaskState, WorkspaceCreate
from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
    ModelToolCall,
)

SPAWN_SPEC: dict[str, Any] = {
    "name": "researcher-1",
    "title": "Researcher 1",
    "purpose": "Investigate one bounded topic.",
    "base_template": "interface-architect",
    "instructions": "Complete the delegated topic and report evidence.",
    "task": {
        "title": "Investigate topic 1",
        "instructions": "Return the verified result for topic 1.",
    },
    "requested_tools": ["workspace.write"],
    "requested_side_effect": "workspace_write",
    "requested_network": False,
}


class _CancelDuringTheChild(ModelProvider):
    """Delegates one child and cancels its task from inside the child's model call."""

    name = "delegation-race-test"

    def __init__(self, store: Any) -> None:
        self.store = store
        self.cancelled_task_id: str | None = None
        self.parent_saw: list[dict[str, Any]] = []

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        if request.metadata.get("delegated_by"):
            if self.cancelled_task_id is None:
                task_id = str(request.metadata["task_id"])
                # Exactly what ``run_termination.resolve_run_participants`` writes when
                # the control plane unwinds a run: the child's outcome is decided while
                # the child is still mid-flight.
                self.store.update_task_state(task_id, TaskState.CANCELLED)
                self.store.update_agent_state(str(request.agent_instance_id), AgentState.CANCELLED)
                self.cancelled_task_id = task_id
            return ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=entry.model,
                content="verified:topic 1",
            )
        tool_messages = [message for message in request.messages if message.role == "tool"]
        if tool_messages:
            self.parent_saw = [json.loads(message.content) for message in tool_messages]
            return ModelResponse(
                request_id=request.request_id,
                provider=self.name,
                model=entry.model,
                content="SYNTHESIZED",
            )
        return ModelResponse(
            request_id=request.request_id,
            provider=self.name,
            model=entry.model,
            content="Delegating one bounded task.",
            finish_reason="tool_calls",
            tool_calls=[ModelToolCall(id="delegate-1", name="agent.spawn", arguments=SPAWN_SPEC)],
        )

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True}


def _register(state: Any, provider: ModelProvider) -> None:
    state.models.register_provider(provider)
    state.models.register_model(
        ModelCatalogEntry(
            provider=provider.name,
            model="root",
            profiles={
                "logical/general",
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
            },
            capabilities={"tools"},
            context_tokens=128_000,
            priority=0,
        )
    )


def _events(state: Any, run_id: str, kind: str, aggregate_id: str) -> list[Any]:
    return [
        event
        for event in state.journal.list(run_id, limit=10_000)
        if event.event_kind == kind and event.aggregate.id == aggregate_id
    ]


async def test_a_child_cancelled_mid_flight_keeps_its_cancellation(state) -> None:
    provider = _CancelDuringTheChild(state.store)
    _register(state, provider)
    state.control.seed_definitions()
    workspace = await state.control.create_workspace(WorkspaceCreate(name="delegation-race"))
    run = await state.control.create_run(
        workspace.id, RunCreate(title="delegation race", model_profile="logical/reasoning-large")
    )
    run = state.store.update_run_model_profile(run.id, run.model_profile, f"{provider.name}:root")

    # No Conflict may reach the parent: the child losing a lifecycle race is the
    # child's result, not an error that takes the whole turn down.
    await state.runtime.process_message(run.id, "Delegate one bounded task.", "execute")

    task_id = provider.cancelled_task_id
    assert task_id is not None, "the child never ran, so this test proves nothing"

    task = state.store.get_task(task_id)
    assert task.state is TaskState.CANCELLED
    assert state.store.get_agent_instance(task.assignee_agent_instance_id).state is (
        AgentState.CANCELLED
    )
    assert _events(state, run.id, "task.completed", task_id) == [], (
        "the coordinator announced a completion over a decided cancellation"
    )
    # The writer that decided the outcome owns its record. The coordinator, having
    # lost, appends no terminal event of its own for this aggregate -- neither the
    # completion it was about to write nor a duplicate cancellation.
    assert _events(state, run.id, "task.cancelled", task_id) == []
    assert _events(state, run.id, "agent.instance_completed", task.assignee_agent_instance_id) == []

    # ...and the parent is told the truth: the delegation did not complete.
    results = [
        outcome["result"]["structured_value"]["delegation_result"]
        for outcome in (entry.get("outcome", {}) for entry in provider.parent_saw)
        if isinstance(outcome, dict)
        and isinstance(outcome.get("result"), dict)
        and isinstance(outcome["result"].get("structured_value"), dict)
    ]
    assert [result["status"] for result in results] == ["cancelled"], results
    assert state.journal.verify_chain(run.id) == (True, None)
