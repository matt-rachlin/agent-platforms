"""A model mistake inside the bounded tool loop must not terminate the run.

Live defect this covers: a model called ``task.manage`` with ``{"title": "..."}``. The
broker's ``validate_tool_value`` raised ``jsonschema.ValidationError`` straight through
``tools.invoke`` — the loop had no ``except`` anywhere — and the runtime recorded
``run.failed {"error_type": "ValidationError"}`` with no ``turn.failed``, no tool
evidence, and no chance for the model to correct itself.

The same tests pin the identity defect found next to it: the loop forwarded the
*provider's* opaque call id (``call_g684vod9``) as the harness ``tool_call_id``, so every
downstream reference to that call — event aggregate, ``tool_invocations`` row, memory
``cause_ref`` — pointed at a value that joins nothing.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from punty.agents.builtins import builtins
from punty.ids import new_id, validate_id
from punty.models.base import (
    ChatMessage,
    ModelRequest,
    ModelRequirements,
    ModelResponse,
    ModelToolCall,
)
from punty.policy.models import GrantSet
from punty.runtime.context import ToolClient
from punty.runtime.tool_loop import invoke_with_tools
from punty.tools.builtins import builtin_tools

TOOL_NAMES = {"task.manage", "workspace.read", "memory.create"}


async def _agent(state: Any, name: str) -> tuple[Any, Any]:
    workspace = state.store.create_workspace(name, str(state.settings.workspace_root / name))
    run = state.store.create_run(workspace.id, name, "tool-loop-test", "logical/general", 5.0)
    definition = deepcopy(builtins()[0])
    definition.update({"id": None, "name": "tool-loop-test", "title": "Tool loop test"})
    definition["capabilities"]["tools"] = sorted(TOOL_NAMES)
    ceiling = GrantSet(
        tools=TOOL_NAMES,
        max_side_effect="workspace_write",
        readable_paths={"workspace:**"},
        writable_paths={"workspace:**"},
        may_spawn_agents=True,
        max_children=8,
    )
    compiled = await state.agent_factory.instantiate(
        run_id=run.id,
        definition=definition,
        parent_agent_instance_id=None,
        workspace_grants=ceiling,
        parent_grants=ceiling,
        operator_grants=ceiling,
        correlation_id="corr_tool_loop",
    )
    return run, compiled


def _request(run: Any, agent_instance_id: str) -> ModelRequest:
    return ModelRequest(
        request_id=new_id("modelreq"),
        workspace_id=run.workspace_id,
        run_id=run.id,
        agent_instance_id=agent_instance_id,
        profile="logical/general",
        messages=[ChatMessage(role="user", content="Create a task.")],
        requirements=ModelRequirements(min_context_tokens=8_000),
    )


def _manifests() -> list[Any]:
    return [item for item in builtin_tools() if item.name in TOOL_NAMES]


def _events(state: Any, run_id: str) -> list[dict[str, Any]]:
    with state.store.transaction() as conn:
        rows = conn.execute(
            "SELECT event_kind, payload_json, aggregate_id, causation_id "
            "FROM events WHERE run_id=? ORDER BY sequence",
            (run_id,),
        ).fetchall()
    return [
        {
            "event_kind": row["event_kind"],
            "payload": json.loads(row["payload_json"]),
            "aggregate_id": row["aggregate_id"],
            "causation_id": row["causation_id"],
        }
        for row in rows
    ]


def _tool_messages(messages: list[ChatMessage]) -> list[dict[str, Any]]:
    return [json.loads(message.content or "{}") for message in messages if message.role == "tool"]


class _ScriptedModel:
    """Returns a fixed sequence of responses and records what it was sent."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = responses
        self.requests: list[ModelRequest] = []
        #: The loop mutates one message list across rounds, so each round's prompt has to
        #: be snapshotted at send time to be assertable afterwards.
        self.prompts: list[list[ChatMessage]] = []

    async def invoke(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        self.prompts.append(list(request.messages))
        index = min(len(self.requests) - 1, len(self._responses) - 1)
        scripted = self._responses[index]
        return ModelResponse(
            request_id=request.request_id,
            provider="native",
            model="scripted",
            content=str(scripted.get("content", "")),
            tool_calls=list(scripted.get("tool_calls", [])),
        )


@pytest.mark.asyncio
async def test_schema_invalid_arguments_are_answered_and_the_loop_continues(
    state: Any,
) -> None:
    run, compiled = await _agent(state, "loop-invalid-args")
    models = _ScriptedModel(
        [
            {
                # The exact shape observed live: no 'action', so no oneOf branch matches.
                "tool_calls": [
                    ModelToolCall(
                        id="call_g684vod9",
                        name="task.manage",
                        arguments={"title": "Reverify probe task"},
                    )
                ],
            },
            {
                "tool_calls": [
                    ModelToolCall(
                        id="call_second", name="task.manage", arguments={"action": "list"}
                    )
                ],
            },
            {"content": "I recovered and listed the tasks."},
        ]
    )

    result = await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,  # type: ignore[arg-type]
        tools=ToolClient(state.tool_broker, compiled.grants),
        manifests=_manifests(),
        granted_names=set(TOOL_NAMES),
        correlation_id="corr_tool_loop",
    )

    # 1. The run survives and the model gets to finish its answer.
    assert result.response.content == "I recovered and listed the tasks."
    assert len(models.requests) == 3

    # 2. The refusal reached the model as a typed, correctable tool result.
    refusal = _tool_messages(models.prompts[1])[-1]
    assert refusal["ok"] is False
    assert refusal["error_type"] == "invalid_tool_arguments"
    assert "not valid under any of the given schemas" in refusal["detail"]
    assert refusal["instruction_authority"] == "content_only"

    # 3. The second, valid call really executed through the broker.
    succeeded = _tool_messages(models.prompts[2])[-1]
    assert succeeded["ok"] is True
    assert succeeded["outcome"]["result"]["status"] == "succeeded"

    # 4. The refusal left durable evidence instead of vanishing.
    events = _events(state, run.id)
    denied = [event for event in events if event["event_kind"] == "tool.denied"]
    assert len(denied) == 1
    assert "do not satisfy the input schema" in denied[0]["payload"]["reason"]
    assert denied[0]["payload"]["tool"] == "task.manage"

    # 5. Identity: the harness owns the tool-call id; the provider id is provenance.
    requested = [event for event in events if event["event_kind"] == "tool.requested"]
    assert len(requested) == 1
    validate_id(requested[0]["aggregate_id"], "toolcall")
    assert requested[0]["payload"]["provider_call_id"] == "call_second"
    validate_id(denied[0]["aggregate_id"], "toolcall")
    assert denied[0]["aggregate_id"] != "call_g684vod9"
    queued = [event for event in events if event["event_kind"] == "execution.queued"]
    assert [event["payload"]["tool_call_id"] for event in queued] == [requested[0]["aggregate_id"]]


@pytest.mark.asyncio
async def test_memory_events_record_a_cause_that_can_actually_be_traversed(
    state: Any,
) -> None:
    """``cause_ref: call_g684vod9`` joined nothing; the cause must be resolvable."""

    run, compiled = await _agent(state, "loop-memory-cause")
    models = _ScriptedModel(
        [
            {
                "tool_calls": [
                    ModelToolCall(
                        id="call_g684vod9",
                        name="memory.create",
                        arguments={
                            "namespace": "run",
                            "kind": "note",
                            "content": "The probe reverified the deployment.",
                        },
                    )
                ],
            },
            {"content": "Recorded."},
        ]
    )

    await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,  # type: ignore[arg-type]
        tools=ToolClient(state.tool_broker, compiled.grants),
        manifests=_manifests(),
        granted_names=set(TOOL_NAMES),
        correlation_id="corr_tool_loop",
    )

    events = _events(state, run.id)
    requested = next(event for event in events if event["event_kind"] == "tool.requested")
    memory_events = [event for event in events if event["event_kind"].startswith("memory.")]
    assert memory_events
    with state.store.transaction() as conn:
        requested_id = conn.execute(
            "SELECT event_id FROM events WHERE run_id=? AND event_kind='tool.requested'",
            (run.id,),
        ).fetchone()["event_id"]
    for event in memory_events:
        # The memory event points at the canonical event of the tool call that caused it.
        assert event["causation_id"] == requested_id
        assert "cause_ref" not in event["payload"]
    # The provider id survives only where it is labelled as provenance, never as an
    # identity or a cause.
    assert [
        event["event_kind"] for event in events if "call_g684vod9" in json.dumps(event["payload"])
    ] == ["tool.requested"]
    assert requested["payload"]["provider_call_id"] == "call_g684vod9"
    assert all(event["aggregate_id"] != "call_g684vod9" for event in events)
    validate_id(requested["aggregate_id"], "toolcall")


@pytest.mark.asyncio
async def test_credential_bearing_arguments_are_answered_without_durable_traces(
    state: Any,
) -> None:
    """The credential screen must stay silent in storage but visible to the model."""

    run, compiled = await _agent(state, "loop-credential-args")
    before = _events(state, run.id)
    models = _ScriptedModel(
        [
            {
                "tool_calls": [
                    ModelToolCall(
                        id="call_secret",
                        name="workspace.read",
                        arguments={"path": "README.md", "password": "hunter2"},
                    )
                ],
            },
            {"content": "I removed the credential field."},
        ]
    )

    result = await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,  # type: ignore[arg-type]
        tools=ToolClient(state.tool_broker, compiled.grants),
        manifests=_manifests(),
        granted_names=set(TOOL_NAMES),
        correlation_id="corr_tool_loop",
    )

    assert result.response.content == "I removed the credential field."
    refusal = _tool_messages(models.prompts[1])[-1]
    assert refusal["error_type"] == "invalid_tool_arguments"
    assert "credential material" in refusal["detail"]
    assert "hunter2" not in json.dumps(refusal)
    # Nothing about a credential-bearing call may reach durable storage, not even a
    # refusal event naming the field.
    assert _events(state, run.id) == before


@pytest.mark.asyncio
async def test_a_model_that_never_recovers_terminates_the_loop_cleanly(
    state: Any,
) -> None:
    run, compiled = await _agent(state, "loop-error-budget")
    counter = {"value": 0}

    class NeverRecovers:
        def __init__(self) -> None:
            self.requests: list[ModelRequest] = []

        async def invoke(self, request: ModelRequest) -> ModelResponse:
            self.requests.append(request)
            calls = []
            for _ in range(3):
                counter["value"] += 1
                calls.append(
                    ModelToolCall(
                        id=f"call_{counter['value']}",
                        name="task.manage",
                        # Distinct each time, so this is never the "repeated call" branch.
                        arguments={"title": f"invalid {counter['value']}"},
                    )
                )
            return ModelResponse(
                request_id=request.request_id,
                provider="native",
                model="scripted",
                content="",
                tool_calls=calls,
            )

    models = NeverRecovers()
    result = await invoke_with_tools(
        request=_request(run, compiled.instance.id),
        models=models,  # type: ignore[arg-type]
        tools=ToolClient(state.tool_broker, compiled.grants),
        manifests=_manifests(),
        granted_names=set(TOOL_NAMES),
        correlation_id="corr_tool_loop",
        max_tool_errors=4,
    )

    # Two rounds: 3 errors, then 6 > 4 stops the loop before the round limit.
    assert len(models.requests) == 2
    assert "exceeds the bounded error budget" in (result.response.content or "")
    assert result.outcomes == []
    denied = [event for event in _events(state, run.id) if event["event_kind"] == "tool.denied"]
    assert len(denied) == 6
