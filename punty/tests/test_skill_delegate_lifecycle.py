"""The delegate child's state and the event that records it must agree.

``RuntimeSkillExecutor.execute_delegate`` drives a real agent instance through
``running -> completed|failed`` around a bounded Skill turn. It wrote the state and
appended the canonical event as two independent commits, and it wrote the
compensating ``failed`` state *strictly*. Both are now live defects rather than
latent ones, because ``SqlStore`` enforces the transition table:

* a failure between the state write and the append left the child persisted as
  ``completed`` while the journal still said it had only started -- and because
  the append sat outside the ``try/except BaseException``, the compensating
  ``agent.instance_failed`` did not run either;
* the compensating write is ``completed|cancelled -> failed``, which the agent
  table now refuses. Raised from inside an ``except`` block, that ``Conflict``
  *replaces* the exception being compensated for, so the caller is told the
  bookkeeping complaint instead of what actually went wrong. That is reachable
  today: ``terminate_run`` sweeps every non-terminal instance of a cancelled or
  failed run to a terminal state, and such a sweep is exactly the kind of event
  that makes the delegate's own turn fail.

Both tests drive the real ``execute_delegate``; the interleavings are produced by
making a collaborator act at a defined point, never by a sleep or a thread race.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from punty.agents.factory import AgentFactory
from punty.agents.registry import AgentRegistry
from punty.control.lifecycle_states import NON_TERMINAL_AGENT_STATES
from punty.domain import AgentState
from punty.errors import Conflict
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.policy.models import GrantSet
from punty.runtime import RuntimeAdapter, RuntimeExecutionScope
from punty.skills.compiler import SkillCompiler
from punty.skills.execution import RuntimeSkillExecutor
from punty.skills.models import (
    SkillExecutionContext,
    SkillPackagePayload,
    SkillScope,
)


def _delegate_package() -> SkillPackagePayload:
    return SkillPackagePayload(
        manifest={
            "schema_version": 1,
            "name": "bounded-delegate",
            "title": "Bounded delegate",
            "description": "Exercise the delegate lifecycle contract.",
            "version": "1.0.0",
            "command": "bounded-delegate",
            "scope": "system",
            "owner": "punty",
            "status": "enabled",
            "execution": {"mode": "delegate", "agent_profile_ref": "agent://reviewer"},
            "instructions": {"entrypoint": "instructions.md", "modules": []},
            "capability_policy": {
                "required": ["workspace.read"],
                "maximum_side_effect": "read_only",
                "readable_paths": ["workspace:**"],
                "approval_class": "none",
            },
            "allowed_models": ["fake/demo-reasoning"],
            "arguments_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "additionalProperties": False,
            },
            "result_schema": {
                "type": "object",
                "required": ["ok"],
                "properties": {"ok": {"type": "boolean"}},
                "additionalProperties": False,
            },
            "limits": {"max_cost_usd": 1.0, "max_seconds": 30, "max_tool_calls": 3},
            "provenance": {"source": "builtin"},
        },
        files={"instructions.md": "Review only the supplied path."},
    )


def _context(workspace_id: str, run_id: str, agent_id: str) -> SkillExecutionContext:
    return SkillExecutionContext(
        invocation_id="inv_delegate_lifecycle",
        workspace_id=workspace_id,
        run_id=run_id,
        agent_instance_id=agent_id,
        compiled=SkillCompiler().compile_payload(
            _delegate_package(),
            source_scope=SkillScope.SYSTEM,
            workspace_trusted=False,
        ),
        arguments={"path": "src"},
        effective_grants=GrantSet(tools={"workspace.read"}, readable_paths={"workspace:**"}),
        correlation_id="corr_delegate_lifecycle",
    )


class _Factory:
    """Returns an instance created up front, exactly as the real factory would."""

    def __init__(self, child: Any) -> None:
        self.child = child

    async def instantiate(self, **_kwargs: Any) -> Any:
        return SimpleNamespace(instance=self.child)


class _Agents:
    def __init__(self, definition: dict[str, Any]) -> None:
        self.definition = definition

    def by_name(self, _name: str) -> dict[str, Any]:
        return self.definition

    def get(self, _definition_id: str) -> dict[str, Any]:
        return self.definition


class _SucceedingRuntime:
    """Emits the two events a bounded Skill turn is required to produce."""

    def __init__(self, state: Any) -> None:
        self.state = state

    async def process_message(
        self,
        run_id: str,
        content: str,
        mode: str,
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: Any = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None:
        del content, mode, model_profile_override, reasoning_effort, execution_scope
        run = self.state.store.get_run(run_id)
        for kind, payload in (
            ("agent.message_sent", {"message_type": "inform", "content": '{"ok":true}'}),
            ("turn.completed", {"status": "executed"}),
        ):
            await self.state.journal.append(
                EventAppend(
                    event_kind=kind,
                    workspace_id=run.workspace_id,
                    run_id=run.id,
                    turn_id=continuation_id,
                    agent_instance_id=addressed_agent_id,
                    aggregate=AggregateRef(
                        type="agent_message" if kind == "agent.message_sent" else "turn",
                        id=continuation_id or "turn_x",
                    ),
                    actor=Actor(type="agent", id=str(addressed_agent_id)),
                    payload=payload,
                    correlation_id="corr_delegate_lifecycle",
                )
            )


class _SweptThenFailingRuntime:
    """Reproduces the ``terminate_run`` sweep landing on the child mid-turn.

    The sweep is what a cancelled or failed owning run does to every non-terminal
    participant; it is also frequently *why* the delegate's own turn then fails. So
    the child is driven terminal through the ordinary store API first, and only then
    does the turn raise -- the same order the real collision produces.
    """

    def __init__(self, store: Any) -> None:
        self.store = store

    async def process_message(
        self,
        run_id: str,
        content: str,
        mode: str,
        model_profile_override: str | None = None,
        addressed_agent_id: str | None = None,
        reasoning_effort: Any = None,
        continuation_id: str | None = None,
        execution_scope: RuntimeExecutionScope | None = None,
    ) -> None:
        del run_id, content, mode, model_profile_override, reasoning_effort
        del continuation_id, execution_scope
        self.store.update_agent_state(
            addressed_agent_id,
            AgentState.CANCELLED,
            expected=NON_TERMINAL_AGENT_STATES,
        )
        raise RuntimeError("the model gateway refused the delegate request")


def _authority(state: Any) -> tuple[str, str, str, dict[str, Any]]:
    workspace = state.store.create_workspace("Delegate lifecycle", "/tmp/delegate-lifecycle")
    run = state.store.create_run(workspace.id, "Delegate lifecycle", "root", "logical/general", 1.0)
    definition = state.store.upsert_agent_definition(
        {
            "name": "reviewer",
            "title": "Reviewer",
            "description": "Delegate fixture",
            "source": "test",
            "version": "1.0.0",
        },
        "delegate-lifecycle-reviewer",
    )
    parent = state.store.create_agent_instance(
        run.id,
        definition["id"],
        "invoker",
        "Invoker",
        "logical/general",
        {"workspace.read"},
    )
    return workspace.id, run.id, parent.id, definition


def _executor(state: Any, child: Any, definition: dict[str, Any], runtime: Any):
    return RuntimeSkillExecutor(
        store=state.store,
        journal=state.journal,
        runtime=cast(RuntimeAdapter, runtime),
        factory=cast(AgentFactory, _Factory(child)),
        agents=cast(AgentRegistry, _Agents(definition)),
    )


def _child(state: Any, run_id: str, definition: dict[str, Any], parent_id: str) -> Any:
    return state.store.create_agent_instance(
        run_id,
        definition["id"],
        "reviewer",
        "Reviewer",
        "logical/general",
        {"workspace.read"},
        parent_agent_instance_id=parent_id,
    )


@pytest.mark.asyncio
async def test_a_delegate_failure_reports_its_real_cause_not_a_transition_conflict(
    state: Any,
) -> None:
    workspace_id, run_id, parent_id, definition = _authority(state)
    child = _child(state, run_id, definition, parent_id)
    executor = _executor(state, child, definition, _SweptThenFailingRuntime(state.store))

    with pytest.raises(RuntimeError) as failure:
        await executor.execute_delegate(_context(workspace_id, run_id, parent_id))

    # The cause the operator needs, not "a cancelled agent instance cannot become
    # failed" raised from the compensation.
    assert not isinstance(failure.value, Conflict)
    assert str(failure.value) == "the model gateway refused the delegate request"

    # The outcome already on record is left exactly as the sweep wrote it, and no
    # second terminal event is manufactured for an instance that has one.
    assert state.store.get_agent_instance(child.id).state is AgentState.CANCELLED
    kinds = [
        event.event_kind
        for event in state.journal.list(run_id, limit=10_000)
        if event.agent_instance_id == child.id
    ]
    assert kinds == ["agent.instance_started"]


@pytest.mark.asyncio
async def test_the_delegate_completion_state_and_its_event_land_in_one_transaction(
    state: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed completion append must not leave a ``completed`` child behind.

    Refusing the append is how a database error or a lost connection presents at
    this exact boundary. If the state write and the append are two commits, the
    state survives the failure and the journal never records it -- the store, the
    event log and the Skill invocation then give three different accounts of one
    delegation.
    """

    workspace_id, run_id, parent_id, definition = _authority(state)
    child = _child(state, run_id, definition, parent_id)
    executor = _executor(state, child, definition, _SucceedingRuntime(state))

    original = type(state.journal).append_sync

    def append_sync(self: Any, request: EventAppend) -> Any:
        if request.event_kind == "agent.instance_completed":
            raise RuntimeError("authority database rejected the append")
        return original(self, request)

    monkeypatch.setattr(type(state.journal), "append_sync", append_sync)

    with pytest.raises(RuntimeError, match="rejected the append"):
        await executor.execute_delegate(_context(workspace_id, run_id, parent_id))

    # Rolled back with its event: the child is still running, not a completed
    # instance the journal has never heard finish.
    assert state.store.get_agent_instance(child.id).state is AgentState.RUNNING
    kinds = [
        event.event_kind
        for event in state.journal.list(run_id, limit=10_000)
        if event.agent_instance_id == child.id
    ]
    assert "agent.instance_completed" not in kinds


@pytest.mark.asyncio
async def test_the_delegate_happy_path_still_completes_and_cites_its_event(
    state: Any,
) -> None:
    workspace_id, run_id, parent_id, definition = _authority(state)
    child = _child(state, run_id, definition, parent_id)
    executor = _executor(state, child, definition, _SucceedingRuntime(state))

    result = await executor.execute_delegate(_context(workspace_id, run_id, parent_id))

    assert result.value == {"ok": True}
    assert state.store.get_agent_instance(child.id).state is AgentState.COMPLETED
    completed = [
        event
        for event in state.journal.list(run_id, limit=10_000)
        if event.event_kind == "agent.instance_completed" and event.agent_instance_id == child.id
    ]
    assert len(completed) == 1
    assert completed[0].event_id in result.evidence_refs
