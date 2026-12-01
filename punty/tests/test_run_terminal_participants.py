"""A terminal run never leaves a participant non-terminal.

Measured on the live deployment: 14 failed runs owned an agent instance still in
``running``, and ``GET /runs/{id}/agents`` reported those agents as live hours after
the run had ended. ``run.failed`` was recorded with no task or agent-instance
resolution at all, so the journal's last word on the instance was
``agent.instance_started``.

The invariant under test is ordering as well as outcome: the participant terminals
must precede ``run.<terminal>`` in the journal, because events appended after a
terminal run event describe a history that did not happen.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from punty.control.run_termination import (
    TERMINAL_AGENT_STATES,
    TERMINAL_TASK_STATES,
    leaked_runs,
    non_terminal_participants,
)
from punty.domain import (
    TERMINAL_RUN_STATES,
    AgentState,
    RunCreate,
    RunState,
    TaskState,
    WorkspaceCreate,
)
from punty.models.base import (
    ModelCatalogEntry,
    ModelProvider,
    ModelRequest,
    ModelResponse,
)

SRC = Path(__file__).resolve().parents[1] / "src" / "punty"


@pytest.fixture()
async def graph_state(harness_env: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("PUNTY_RUNTIME", "langgraph")
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    state = build_state()
    state.control.seed_definitions()
    try:
        yield state
    finally:
        await state.runtime.close()


class ExplodingProvider(ModelProvider):
    """Fails the turn *after* the run has a live agent instance on record.

    The instance is created and started before the first model call, so raising here
    reproduces exactly the live shape: a failed run whose agent never stopped.
    """

    name = "exploding-fake"

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
        self.started.set()
        raise RuntimeError("the provider fell over mid-turn")

    async def health(self) -> dict[str, Any]:
        return {"provider": self.name, "healthy": True}


def _install_exploding_provider(state: Any) -> ExplodingProvider:
    provider = ExplodingProvider()
    state.models.register_provider(provider)
    state.models.register_model(
        ModelCatalogEntry(
            provider=provider.name,
            model="boom-1",
            profiles={
                "logical/general",
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
            },
            capabilities={"tools", "structured_output"},
            context_tokens=128_000,
            priority=1,
        )
    )
    return provider


async def _new_run(state: Any, title: str, *, selection: str = "exploding-fake:boom-1"):
    workspace = await state.control.create_workspace(WorkspaceCreate(name=f"ws-{title[:8]}"))
    run = await state.control.create_run(workspace.id, RunCreate(title=title))
    return state.store.update_run_model_profile(run.id, run.model_profile, selection)


def _kinds(state: Any, run_id: str) -> list[str]:
    return [event.event_kind for event in state.journal.list(run_id, limit=10_000)]


async def _await_terminal(state: Any, run_id: str, timeout: float = 10.0) -> RunState:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        run_state = state.store.get_run(run_id).state
        if run_state in TERMINAL_RUN_STATES:
            return run_state
        await asyncio.sleep(0.02)
    raise AssertionError(f"run {run_id} never reached a terminal state")


# -- the defect ------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_failed_run_resolves_every_agent_instance_and_task(graph_state) -> None:
    """Fails against the pre-fix code: the run went ``failed`` with a running agent."""

    state = graph_state
    provider = _install_exploding_provider(state)
    run = await _new_run(state, "mid-turn failure")

    state.runtime.submit_message(run.id, "Say something.", "discuss")
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    assert await _await_terminal(state, run.id) is RunState.FAILED

    instances = state.store.list_agent_instances(run.id)
    # The run genuinely had a live participant; otherwise this test proves nothing.
    assert instances, "the turn must have created an agent instance to be a regression"
    stray_tasks, stray_agents = non_terminal_participants(state.store, run.id)
    assert stray_agents == [], [(a.id, a.state) for a in stray_agents]
    assert stray_tasks == [], [(t.id, t.state) for t in stray_tasks]
    assert all(instance.state is AgentState.FAILED for instance in instances)

    kinds = _kinds(state, run.id)
    terminal_index = kinds.index("run.failed")
    assert "agent.instance_failed" in kinds
    assert kinds.index("agent.instance_failed") < terminal_index
    # Nothing may follow the run's terminal event.
    assert "run.failed" not in kinds[terminal_index + 1 :]
    assert state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.asyncio
async def test_a_failed_run_fails_started_work_and_cancels_work_never_begun(
    graph_state,
) -> None:
    """A task that never started did not fail; it was abandoned."""

    state = graph_state
    provider = _install_exploding_provider(state)
    run = await _new_run(state, "mixed task states")
    queued = state.store.create_task(run.id, "never picked up", "queued work", 90)
    running = state.store.create_task(run.id, "in flight", "started work", 91)
    state.store.update_task_state(running.id, TaskState.RUNNING)

    state.runtime.submit_message(run.id, "Say something.", "discuss")
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await _await_terminal(state, run.id)

    assert state.store.get_task(queued.id).state is TaskState.CANCELLED
    assert state.store.get_task(running.id).state is TaskState.FAILED
    kinds = _kinds(state, run.id)
    assert kinds.index("task.failed") < kinds.index("run.failed")
    assert kinds.index("task.cancelled") < kinds.index("run.failed")


@pytest.mark.asyncio
async def test_tasks_are_resolved_before_agent_instances(graph_state) -> None:
    """Ordering within the unwind: no instance finishes while a task still claims it."""

    state = graph_state
    provider = _install_exploding_provider(state)
    run = await _new_run(state, "unwind order")
    state.store.create_task(run.id, "left over", "queued work", 92)

    state.runtime.submit_message(run.id, "Say something.", "discuss")
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await _await_terminal(state, run.id)

    kinds = _kinds(state, run.id)
    assert kinds.index("task.cancelled") < kinds.index("agent.instance_failed")
    assert kinds.index("agent.instance_failed") < kinds.index("run.failed")


@pytest.mark.asyncio
async def test_an_already_terminal_participant_keeps_its_own_outcome(graph_state) -> None:
    """The sweep is a backstop, not an overwrite: a decided outcome survives it."""

    state = graph_state
    provider = _install_exploding_provider(state)
    run = await _new_run(state, "decided outcome")
    done = state.store.create_task(run.id, "already done", "finished work", 93)
    state.store.update_task_state(done.id, TaskState.COMPLETED)

    state.runtime.submit_message(run.id, "Say something.", "discuss")
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await _await_terminal(state, run.id)

    assert state.store.get_task(done.id).state is TaskState.COMPLETED
    assert _kinds(state, run.id).count("task.completed") == 0


@pytest.mark.asyncio
async def test_no_terminal_run_anywhere_leaks_a_participant(graph_state) -> None:
    """The whole-store predicate the reconciliation and the API depend on."""

    state = graph_state
    provider = _install_exploding_provider(state)
    run = await _new_run(state, "store wide")
    state.runtime.submit_message(run.id, "Say something.", "discuss")
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await _await_terminal(state, run.id)

    assert [r.id for r in leaked_runs(state.store)] == []


@pytest.mark.asyncio
async def test_termination_is_idempotent(graph_state) -> None:
    """A runtime and the control plane racing to end a run produce one set of events."""

    from punty.control.run_termination import terminate_run
    from punty.events.models import Actor

    state = graph_state
    provider = _install_exploding_provider(state)
    run = await _new_run(state, "idempotent")
    state.runtime.submit_message(run.id, "Say something.", "discuss")
    await asyncio.wait_for(provider.started.wait(), timeout=5)
    await _await_terminal(state, run.id)
    before = len(state.journal.list(run.id, limit=10_000))

    envelope = await terminate_run(
        state.store,
        state.journal,
        run.id,
        RunState.CANCELLED,
        correlation_id="corr_test",
        actor=Actor(type="system", id="control_plane"),
        reason="a second attempt at ending the same run",
    )

    assert envelope is None
    assert state.store.get_run(run.id).state is RunState.FAILED
    assert len(state.journal.list(run.id, limit=10_000)) == before


@pytest.mark.asyncio
async def test_cancel_still_resolves_participants_through_the_shared_path(
    graph_state,
) -> None:
    """The cancel path keeps the behaviour it had before it was routed through here."""

    state = graph_state
    run = await _new_run(state, "cancel path")
    definition = state.store.list_agent_definitions()[0]
    instance = state.store.create_agent_instance(
        run.id,
        definition["id"],
        "root",
        "Root",
        "logical/general",
        [],
        state=AgentState.RUNNING,
    )
    task = state.store.create_task(run.id, "left over", "queued work", 94)

    await state.control.cancel_run(run.id)

    assert state.store.get_run(run.id).state is RunState.CANCELLED
    assert state.store.get_task(task.id).state is TaskState.CANCELLED
    assert state.store.get_agent_instance(instance.id).state is AgentState.CANCELLED
    kinds = _kinds(state, run.id)
    assert kinds.index("task.cancelled") < kinds.index("agent.instance_cancelled")
    assert kinds.index("agent.instance_cancelled") < kinds.index("run.cancelled")


# -- reconciliation of history ---------------------------------------------------------
async def _leaked_run(state: Any, title: str):
    """A terminal run with a live participant, i.e. the pre-fix shape on disk."""

    run = await _new_run(state, title)
    definition = state.store.list_agent_definitions()[0]
    instance = state.store.create_agent_instance(
        run.id,
        definition["id"],
        "root",
        "Root",
        "logical/general",
        [],
        state=AgentState.RUNNING,
    )
    task = state.store.create_task(run.id, "left over", "queued work", 95)
    # Written directly, exactly as the pre-fix code did: no unwind, no participant
    # events, straight to the terminal state.
    state.store.update_run_state(run.id, RunState.FAILED)
    return run, instance, task


@pytest.mark.asyncio
async def test_reconciliation_reports_without_writing_by_default(graph_state) -> None:
    from punty.control.reconcile import reconcile_terminal_runs

    state = graph_state
    run, instance, task = await _leaked_run(state, "historical leak")

    report = await reconcile_terminal_runs(state.store, state.journal)

    assert report.applied is False
    assert [r.run_id for r in report.repairs] == [run.id]
    assert report.repairs[0].agent_instance_ids == [instance.id]
    assert report.repairs[0].task_ids == [task.id]
    # Nothing moved.
    assert state.store.get_agent_instance(instance.id).state is AgentState.RUNNING
    assert state.store.get_task(task.id).state is TaskState.QUEUED


@pytest.mark.asyncio
async def test_reconciliation_repairs_and_is_idempotent(graph_state) -> None:
    from punty.control.reconcile import reconcile_terminal_runs

    state = graph_state
    run, instance, task = await _leaked_run(state, "repair me")

    first = await reconcile_terminal_runs(state.store, state.journal, apply=True)

    assert first.applied is True
    assert first.run_count == 1 and first.agent_count == 1 and first.task_count == 1
    assert state.store.get_agent_instance(instance.id).state is AgentState.FAILED
    assert state.store.get_task(task.id).state is TaskState.CANCELLED
    assert leaked_runs(state.store) == []
    # The repair is on the record, marked as a repair rather than a lifecycle event.
    repair_events = [
        event
        for event in state.journal.list(run.id, limit=10_000)
        if event.actor.id == "reconciliation"
    ]
    assert {event.event_kind for event in repair_events} == {
        "task.cancelled",
        "agent.instance_failed",
    }

    second = await reconcile_terminal_runs(state.store, state.journal, apply=True)

    assert second.run_count == 0
    assert second.repairs == []


@pytest.mark.asyncio
async def test_reconciliation_leaves_a_live_run_alone(graph_state) -> None:
    """Only terminal runs are swept; work still in flight is not 'repaired'."""

    from punty.control.reconcile import reconcile_terminal_runs

    state = graph_state
    run = await _new_run(state, "still running")
    definition = state.store.list_agent_definitions()[0]
    instance = state.store.create_agent_instance(
        run.id,
        definition["id"],
        "root",
        "Root",
        "logical/general",
        [],
        state=AgentState.RUNNING,
    )
    state.store.update_run_state(run.id, RunState.RUNNING)

    report = await reconcile_terminal_runs(state.store, state.journal, apply=True)

    assert report.run_count == 0
    assert state.store.get_agent_instance(instance.id).state is AgentState.RUNNING


# -- structural enforcement ------------------------------------------------------------
_TERMINAL_NAMES = {state.name for state in TERMINAL_RUN_STATES}
_ALLOWED = {"control/run_termination.py"}


def test_only_run_termination_may_write_a_terminal_run_state() -> None:
    """One enforced path, checked structurally rather than by convention.

    Three call sites each remembering to unwind is how this defect survived two
    remediation rounds. A new ``update_run_state(..., RunState.FAILED)`` anywhere else
    reintroduces it, so the scan refuses one.
    """

    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        if relative in _ALLOWED:
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute) or func.attr != "update_run_state":
                continue
            for argument in node.args + [kw.value for kw in node.keywords]:
                if (
                    isinstance(argument, ast.Attribute)
                    and isinstance(argument.value, ast.Name)
                    and argument.value.id == "RunState"
                    and argument.attr in _TERMINAL_NAMES
                ):
                    offenders.append(f"{relative}:{node.lineno} -> RunState.{argument.attr}")
    assert offenders == [], (
        "terminal run states must be written through "
        "punty.control.run_termination.terminate_run: " + "; ".join(offenders)
    )


def test_terminal_participant_sets_cover_every_end_state() -> None:
    """A state added to an enum without being classified would silently leak."""

    assert {
        TaskState.COMPLETED,
        TaskState.FAILED,
        TaskState.CANCELLED,
    } == TERMINAL_TASK_STATES
    assert {
        AgentState.COMPLETED,
        AgentState.FAILED,
        AgentState.CANCELLED,
        AgentState.EXPIRED,
    } == TERMINAL_AGENT_STATES
