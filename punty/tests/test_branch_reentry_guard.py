"""Re-entering a fan-out branch that already finished must not re-run it.

This replaces a test that asserted two substrings of ``inspect.getsource()``. That
test could not fail for the thing it was named after: with the guard's effect
removed — ``completed = self._completed_branch_result(...)`` still called, its
result discarded — the whole non-live suite stayed green, because nothing
executed the path.

The window, stated plainly. A branch applies its durable side effects (task
state, agent state, canonical events) and only afterwards does LangGraph persist
its graph write. When a sibling fails, Pregel cancels the others, so a branch can
have completed every side effect and still lose its graph write. Resume then
re-dispatches it; because that branch already drove its own agent to a terminal
state, the tool broker refuses the replay with ``tool execution agent is
terminal`` and the whole resume fails.

**What this test simulates, and what it does not.** Reaching that window requires
the branch to yield the loop after its completion has committed and before it
returns. That window is now genuinely open on the shipped path: the branch's
completion is one transaction offloaded to a worker thread
(``LangGraphRuntime._commit_branch_completion``), and an offload is a real
suspension of the branch coroutine. What this test still controls is *when* the
sibling failure lands inside it — it holds the branch at the hub publish that
follows the commit, so the interleaving is deterministic rather than timed. The
suspension is an ``asyncio.Event``, never a sleep.

The seam is ``EventHub.publish`` rather than ``EventJournal.append`` because the
``task.completed`` append now happens *inside* the completion transaction, via
``append_sync``; ``publish`` is the first thing that runs after that transaction
commits, so parking there means every durable side effect has landed and only
the Pregel graph write is still outstanding. That is exactly the state the guard
exists for.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

pytest.importorskip("langgraph", reason="requires the 'agents' optional dependency group")

from punty.domain import ApprovalDecision, RunCreate, WorkspaceCreate  # noqa: E402
from punty.events.hub import EventHub  # noqa: E402
from punty.events.models import EventEnvelope  # noqa: E402
from punty.runtime.graph_runtime import BranchExecutionError  # noqa: E402
from punty.runtime.plan import TaskSpec, TeamPlan, ToolCallSpec  # noqa: E402
from punty.runtime.spawning import ChildAgentRequest  # noqa: E402

FIRST_PASS_TIMEOUT_S = 90.0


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


def _flaky_plan_factory(unlock_name: str):
    """Three parallel branches; the middle one reads a file that does not exist yet."""

    def planner(run, goal: str) -> TeamPlan:
        def child(name: str) -> ChildAgentRequest:
            return ChildAgentRequest(
                name=name,
                purpose=f"Branch {name}.",
                base_template="interface-architect",
                requested_tools=frozenset({"workspace.read", "workspace.write", "workspace.list"}),
                requested_side_effect="workspace_write",
            )

        return TeamPlan(
            topology="fan_out_fan_in",
            tasks=(
                TaskSpec(
                    "branch-alpha",
                    "Write alpha evidence.",
                    child("branch-alpha-agent"),
                    (ToolCallSpec("workspace.write", {"path": "alpha.txt", "content": "alpha\n"}),),
                ),
                TaskSpec(
                    "branch-beta",
                    "Read a prerequisite that is missing on the first attempt.",
                    child("branch-beta-agent"),
                    (ToolCallSpec("workspace.read", {"path": unlock_name}),),
                ),
                TaskSpec(
                    "branch-gamma",
                    "Write gamma evidence.",
                    child("branch-gamma-agent"),
                    (ToolCallSpec("workspace.write", {"path": "gamma.txt", "content": "gamma\n"}),),
                ),
            ),
            approval_kind="network_egress",
            approval_title="Review fan-out results",
            approval_summary="Approve the joined fan-out results.",
            approval_details={},
            final_message="Fan-out complete.",
        )

    return planner


def _suspend_completions_until(monkeypatch: pytest.MonkeyPatch, release: asyncio.Event) -> None:
    """Hold each branch after its completion commits, until released.

    The completion transaction has already committed when this runs, so the
    branch's durable record — task row, agent row and ``task.completed`` event —
    is exactly what it would be in production. What changes is only that the
    branch has not yet returned when the failing sibling tears the superstep
    down.
    """

    original = EventHub.publish

    async def publish(self: EventHub, event: EventEnvelope) -> None:
        await original(self, event)
        if event.event_kind == "task.completed" and not release.is_set():
            await release.wait()

    monkeypatch.setattr(EventHub, "publish", publish)


async def _new_run(state, title: str):
    workspace = await state.control.create_workspace(WorkspaceCreate(name="graph-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title=title))
    return state.store.update_run_model_profile(run.id, run.model_profile, "fake:demo-reasoning")


async def test_a_branch_that_lost_its_graph_write_is_not_re_executed_on_resume(
    graph_state, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()
    _suspend_completions_until(monkeypatch, release)

    runtime = graph_state.runtime
    runtime.planner = _flaky_plan_factory("unlock.txt")
    run = await _new_run(graph_state, "fan out")

    with pytest.raises(BranchExecutionError) as failure:
        await asyncio.wait_for(
            runtime.process_message(run.id, "Run three parallel branches.", "execute"),
            FIRST_PASS_TIMEOUT_S,
        )
    release.set()

    tasks = {task.title: task for task in graph_state.store.list_tasks(run.id)}
    names = {task.id: title for title, task in tasks.items()}
    assert failure.value.task_id == tasks["branch-beta"].id
    # Alpha and gamma finished every durable side effect before the cancellation.
    assert tasks["branch-alpha"].state.value == "completed"
    assert tasks["branch-gamma"].state.value == "completed"
    assert tasks["branch-beta"].state.value == "failed"

    beta_workspace = Path(
        graph_state.store.get_agent_instance(
            tasks["branch-beta"].assignee_agent_instance_id
        ).workspace_path
    )
    (beta_workspace / "unlock.txt").write_text("unlocked\n", encoding="utf-8")

    before_resume = graph_state.journal.latest_sequence(run.id)
    await runtime.resume_thread(run.id)

    def after(kind: str) -> list[str]:
        return [
            names.get(event.task_id, event.task_id)
            for event in graph_state.journal.list(
                run.id, after_sequence=before_resume, limit=10_000
            )
            if event.event_kind == kind and event.task_id is not None
        ]

    # The window really opened: all three branches lost their graph write and are
    # re-dispatched. Without this the test would pass vacuously on a resume that
    # never re-entered a completed branch, and would prove nothing about the guard.
    dispatched = [
        names.get(event.task_id, event.task_id)
        for event in graph_state.journal.list(run.id, after_sequence=before_resume, limit=10_000)
        if event.event_kind == "graph.node_started"
        and event.payload.get("node") == "execute_agent"
        and event.task_id is not None
    ]
    assert sorted(dispatched) == ["branch-alpha", "branch-beta", "branch-gamma"], (
        "the completed branches kept their graph writes, so re-entry never happened "
        "and this test is not exercising the guard"
    )

    # Only the branch that has work left does any of it.
    assert after("task.started") == ["branch-beta"]
    assert "branch-alpha" not in after("model.request_completed")
    assert "branch-gamma" not in after("model.request_completed")

    # And the branches that did not re-run keep exactly the one completion they
    # already recorded — the guard replays what happened, it does not manufacture
    # a second one.
    completions = [
        names.get(event.task_id, event.task_id)
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "task.completed"
    ]
    assert completions.count("branch-alpha") == 1
    assert completions.count("branch-gamma") == 1

    # The resume carries the run forward instead of stranding it: without the
    # guard the replay is refused ("tool execution agent is terminal"), the
    # resume raises, and alpha and gamma are left stuck in `running`.
    final = {
        title: graph_state.store.get_task(task.id).state.value for title, task in tasks.items()
    }
    assert final == {
        "branch-alpha": "completed",
        "branch-beta": "completed",
        "branch-gamma": "completed",
    }

    approvals = graph_state.store.list_approvals(run_id=run.id)
    assert len(approvals) == 1
    await graph_state.control.decide_approval(approvals[0].id, ApprovalDecision(decision="approve"))
    await runtime.resume_after_approval(approvals[0].id)
    assert graph_state.store.get_run(run.id).state.value == "completed"
    assert graph_state.journal.verify_chain(run.id) == (True, None)
