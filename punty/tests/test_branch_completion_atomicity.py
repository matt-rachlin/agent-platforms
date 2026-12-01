"""What ``TaskState.COMPLETED`` is allowed to mean for a fan-out branch.

The re-entry guard short-circuits a branch that "already completed". Three things
had to be true for that to be safe, and none of them were:

1. **The predicate must certify the work.** The row was written three durable side
   effects before the branch finished, so a cancellation landing on the
   ``task.completed`` await left a COMPLETED row whose event and reply message were
   never written -- and the guard then guaranteed they never would be. The run
   reported ``completed`` while the event-sourced task board showed two of three
   tasks still ``started``, with a verifying hash chain. Fixed by making the task
   row, the agent row and the event one transaction.
2. **The replay must be the recorded outcome.** It fabricated a placeholder summary
   and an empty ``tool_calls`` list, so branches that had each performed a
   successful ``workspace.write`` were shown to the approving operator as having
   performed none -- and that result set is what the continuation approval's
   SHA-256 is taken over. Fixed by replaying the canonical event's payload.
3. **The predicate must be about *this* branch.** ``TASK_TRANSITIONS`` deliberately
   lets an operator close a task out through ``PATCH /tasks/{id}`` while the run is
   merely ``interrupted``, and a row read cannot tell that edit from a branch's own
   completion -- so an operator's task-board bookkeeping silently authorized the
   runtime to skip a declared tool program and report success for it. Fixed by
   keying on the ``task.completed`` event's author.

Each test drives a real fan-out through ``process_message``/``resume_thread``; none
of them inspects source text.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("langgraph", reason="requires the 'agents' optional dependency group")

from punty.domain import RunCreate, TaskState, WorkspaceCreate  # noqa: E402
from punty.events.hub import EventHub  # noqa: E402
from punty.events.journal import EventJournal  # noqa: E402
from punty.events.models import EventAppend, EventEnvelope  # noqa: E402
from punty.runtime.graph_runtime import BranchExecutionError  # noqa: E402
from punty.runtime.plan import TaskSpec, TeamPlan, ToolCallSpec  # noqa: E402
from punty.runtime.spawning import ChildAgentRequest  # noqa: E402

TIMEOUT_S = 90.0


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


def _child(name: str) -> ChildAgentRequest:
    return ChildAgentRequest(
        name=name,
        purpose=f"Branch {name}.",
        base_template="interface-architect",
        requested_tools=frozenset({"workspace.read", "workspace.write", "workspace.list"}),
        requested_side_effect="workspace_write",
    )


def _single_branch_plan(run, goal: str) -> TeamPlan:
    return TeamPlan(
        topology="fan_out_fan_in",
        tasks=(
            TaskSpec(
                "branch-solo",
                "Write solo evidence.",
                _child("branch-solo-agent"),
                (ToolCallSpec("workspace.write", {"path": "solo.txt", "content": "solo\n"}),),
            ),
        ),
        approval_kind="network_egress",
        approval_title="Review results",
        approval_summary="Approve the joined results.",
        approval_details={},
        final_message="Done.",
    )


def _flaky_plan(run, goal: str) -> TeamPlan:
    """Three parallel branches; the middle one reads a file that does not exist yet."""

    return TeamPlan(
        topology="fan_out_fan_in",
        tasks=(
            TaskSpec(
                "branch-alpha",
                "Write alpha evidence.",
                _child("branch-alpha-agent"),
                (ToolCallSpec("workspace.write", {"path": "alpha.txt", "content": "alpha\n"}),),
            ),
            TaskSpec(
                "branch-beta",
                "Read a prerequisite that is missing on the first attempt.",
                _child("branch-beta-agent"),
                (ToolCallSpec("workspace.read", {"path": "unlock.txt"}),),
            ),
            TaskSpec(
                "branch-gamma",
                "Write gamma evidence.",
                _child("branch-gamma-agent"),
                (ToolCallSpec("workspace.write", {"path": "gamma.txt", "content": "gamma\n"}),),
            ),
        ),
        approval_kind="network_egress",
        approval_title="Review fan-out results",
        approval_summary="Approve the joined fan-out results.",
        approval_details={},
        final_message="Fan-out complete.",
    )


async def _new_run(state, title: str):
    workspace = await state.control.create_workspace(WorkspaceCreate(name="graph-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title=title))
    return state.store.update_run_model_profile(run.id, run.model_profile, "fake:demo-reasoning")


def _tasks_by_title(state, run_id: str) -> dict[str, object]:
    return {task.title: task for task in state.store.list_tasks(run_id)}


def _completion_events(state, run_id: str, task_id: str) -> list[EventEnvelope]:
    return [
        event
        for event in state.journal.list(run_id, limit=10_000)
        if event.event_kind == "task.completed" and event.aggregate.id == task_id
    ]


# ----------------------------------------------------------------------------------
# 1. the row and its event commit together
# ----------------------------------------------------------------------------------
async def test_a_completion_whose_event_cannot_be_written_leaves_no_completed_row(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store and the canonical log must not be able to disagree about a branch.

    The failing append stands in for any reason the completion transaction does not
    commit. What matters is the *pair*: if the row can land without its event, then
    COMPLETED no longer certifies the work, and the re-entry guard is reading a
    predicate that means nothing.
    """

    original = EventJournal.append_sync

    def append_sync(self: EventJournal, request: EventAppend) -> EventEnvelope:
        if request.event_kind == "task.completed":
            raise RuntimeError("authority store refused the completion append")
        return original(self, request)

    monkeypatch.setattr(EventJournal, "append_sync", append_sync)

    runtime = graph_state.runtime
    runtime.planner = _single_branch_plan
    run = await _new_run(graph_state, "atomic completion")

    with pytest.raises(RuntimeError, match="refused the completion append"):
        await asyncio.wait_for(
            runtime.process_message(run.id, "Run one branch.", "execute"), TIMEOUT_S
        )

    task = _tasks_by_title(graph_state, run.id)["branch-solo"]
    agent = graph_state.store.get_agent_instance(task.assignee_agent_instance_id)
    assert graph_state.store.get_task(task.id).state is not TaskState.COMPLETED
    assert agent.state.value != "completed"
    assert _completion_events(graph_state, run.id, task.id) == []
    assert graph_state.journal.verify_chain(run.id) == (True, None)


# ----------------------------------------------------------------------------------
# 2. the replay returns what was recorded
# ----------------------------------------------------------------------------------
def _hold_branches_after_they_commit(
    monkeypatch: pytest.MonkeyPatch, release: asyncio.Event
) -> None:
    """Park each branch between its completion commit and its return.

    Every durable side effect has landed at that point and only the Pregel graph
    write is outstanding -- exactly the state the re-entry guard exists for. The
    seam is the hub publish that follows the completion transaction.
    """

    original = EventHub.publish

    async def publish(self: EventHub, event: EventEnvelope) -> None:
        await original(self, event)
        if event.event_kind == "task.completed" and not release.is_set():
            await release.wait()

    monkeypatch.setattr(EventHub, "publish", publish)


async def test_a_replayed_branch_reports_the_tool_calls_it_actually_made(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    _hold_branches_after_they_commit(monkeypatch, release)

    runtime = graph_state.runtime
    runtime.planner = _flaky_plan
    run = await _new_run(graph_state, "fan out")

    with pytest.raises(BranchExecutionError):
        await asyncio.wait_for(
            runtime.process_message(run.id, "Run three parallel branches.", "execute"), TIMEOUT_S
        )
    release.set()

    tasks = _tasks_by_title(graph_state, run.id)
    beta_workspace = Path(
        graph_state.store.get_agent_instance(
            tasks["branch-beta"].assignee_agent_instance_id
        ).workspace_path
    )
    (beta_workspace / "unlock.txt").write_text("unlocked\n", encoding="utf-8")

    before_resume = graph_state.journal.latest_sequence(run.id)
    state = await asyncio.wait_for(runtime.resume_thread(run.id), TIMEOUT_S)

    # Precondition: the completed branches really were re-entered, so the replay path
    # ran. Without this the assertions below could pass vacuously.
    redispatched = {
        event.task_id
        for event in graph_state.journal.list(run.id, after_sequence=before_resume, limit=10_000)
        if event.event_kind == "graph.node_started" and event.payload.get("node") == "execute_agent"
    }
    assert tasks["branch-alpha"].id in redispatched
    assert tasks["branch-gamma"].id in redispatched

    # This is the `results` channel `_review_hook` hashes into the continuation
    # approval and hands the operator: one entry per branch, each wrapping the value
    # `_run_branch` returned.
    outcomes = {
        entry["task_id"]: entry["result"]
        for entry in state.get("results", [])
        if isinstance(entry, dict) and isinstance(entry.get("result"), dict)
    }
    replayed = {
        task_id: result for task_id, result in outcomes.items() if result.get("replayed") is True
    }
    assert set(replayed) == {tasks["branch-alpha"].id, tasks["branch-gamma"].id}, outcomes

    for task_id, result in replayed.items():
        # The fabricated placeholder reported no tool calls at all. Each of these
        # branches performed a successful workspace.write, and that record was in the
        # journal the whole time -- in the very event the replay now reads.
        assert result["tool_calls"] == [{"tool_name": "workspace.write", "status": "succeeded"}], (
            task_id,
            result,
        )
        # ...and the summary is the model's own output, not "<title> already completed".
        assert result["summary"]
        assert "already completed" not in result["summary"]

    # What the operator is shown matches what the journal recorded, field for field.
    for title in ("branch-alpha", "branch-gamma"):
        recorded = _completion_events(graph_state, run.id, tasks[title].id)[0].payload
        assert replayed[tasks[title].id]["tool_calls"] == recorded["tool_calls"]
        assert replayed[tasks[title].id]["summary"] == recorded["summary"]

    # The recorded outcome is reused, never manufactured a second time.
    for title in ("branch-alpha", "branch-gamma"):
        assert len(_completion_events(graph_state, run.id, tasks[title].id)) == 1


# ----------------------------------------------------------------------------------
# 3. only the branch's own completion authorizes a skip
# ----------------------------------------------------------------------------------
async def test_an_operator_closing_a_task_does_not_authorize_skipping_its_tool_program(
    graph_state,
) -> None:
    """A task-board edit is not evidence that a declared tool program ran.

    Keying the guard on the task row turned a loud, correct, resumable failure into
    a fabricated success: zero ``tool.requested`` events for the branch, a joined
    result claiming it completed, an approval granted on that basis, and a run
    reported ``completed`` for work that never executed and still cannot.
    """

    runtime = graph_state.runtime
    runtime.planner = _flaky_plan
    run = await _new_run(graph_state, "operator bookkeeping")

    with pytest.raises(BranchExecutionError):
        await asyncio.wait_for(
            runtime.process_message(run.id, "Run three parallel branches.", "execute"), TIMEOUT_S
        )

    beta = _tasks_by_title(graph_state, run.id)["branch-beta"]
    assert graph_state.store.get_task(beta.id).state is TaskState.FAILED

    # The operator does ordinary bookkeeping through the public control plane. Both
    # transitions are legal, and the run is `interrupted`, which is not terminal.
    await graph_state.control.update_task(beta.id, {"state": "running"})
    await graph_state.control.update_task(beta.id, {"state": "completed"})
    assert _completion_events(graph_state, run.id, beta.id), "the operator edit did emit one"

    # The precondition beta needs was never repaired, so the honest outcome is that
    # the resume still fails -- not that the branch is skipped and called a success.
    before_resume = graph_state.journal.latest_sequence(run.id)
    with pytest.raises(BranchExecutionError):
        await asyncio.wait_for(runtime.resume_thread(run.id), TIMEOUT_S)

    after = graph_state.journal.list(run.id, after_sequence=before_resume, limit=10_000)
    assert [event for event in after if event.event_kind == "graph.node_started"], (
        "beta was never re-dispatched, so this test is not exercising the guard"
    )
    assert not [
        event
        for event in after
        if event.event_kind == "task.completed" and event.aggregate.id == beta.id
    ], "the runtime manufactured a completion for a branch that never ran"
    assert graph_state.store.get_run(run.id).state.value != "completed"
    assert graph_state.journal.verify_chain(run.id) == (True, None)
