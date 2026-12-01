"""LangGraph runtime tests.

Every test here needs the optional ``agents`` dependency group. The module skips as a
whole when it is absent so that a bare install keeps running the offline demo suite.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("langgraph", reason="requires the 'agents' optional dependency group")

from punty.agents.builtins import builtins  # noqa: E402
from punty.domain import (  # noqa: E402
    ApprovalDecision,
    RunCreate,
    WorkspaceCreate,
    WorkspaceState,
)
from punty.errors import PolicyDenied  # noqa: E402
from punty.ids import new_id  # noqa: E402
from punty.models.base import ModelCatalogEntry, ModelRequest, ModelResponse  # noqa: E402
from punty.models.providers.fake import FakeModelProvider  # noqa: E402
from punty.runtime.graph_runtime import BranchExecutionError  # noqa: E402
from punty.runtime.plan import (  # noqa: E402
    TaskSpec,
    TeamPlan,
    ToolCallSpec,
    default_team_plan,
)
from punty.runtime.spawning import (  # noqa: E402
    CapabilityEscalation,
    ChildAgentRequest,
)
from punty.tools.models import (  # noqa: E402
    ToolAuthority,
    ToolConnectionCreate,
    ToolManifest,
    ToolPackageCreate,
    ToolRequest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
PHASE_SCRIPT = REPO_ROOT / "tests" / "support" / "graph_restart_phase.py"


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


async def _new_run(state, title: str = "graph run"):
    workspace = await state.control.create_workspace(WorkspaceCreate(name="graph-ws"))
    run = await state.control.create_run(workspace.id, RunCreate(title=title))
    return state.store.update_run_model_profile(run.id, run.model_profile, "fake:demo-reasoning")


def _kinds(state, run_id: str) -> list[str]:
    return [event.event_kind for event in state.journal.list(run_id, limit=10_000)]


def _enable_execution_broker_fixture(runtime) -> None:
    """Opt into the legacy orchestration fixture explicitly for graph mechanics tests."""
    runtime.planner = lambda run, goal: default_team_plan(run, goal)


# --------------------------------------------------------------------------------------
# runtime selection
# --------------------------------------------------------------------------------------
def test_demo_runtime_is_the_default(harness_env: Path) -> None:
    from punty.config import get_settings
    from punty.runtime.demo import DemoRuntime

    get_settings.cache_clear()
    from punty.api.app import build_state

    state = build_state()
    assert state.settings.runtime == "demo"
    assert isinstance(state.runtime, DemoRuntime)


async def test_langgraph_runtime_is_selectable(graph_state) -> None:
    from punty.runtime.graph_runtime import LangGraphRuntime

    assert graph_state.settings.runtime == "langgraph"
    assert isinstance(graph_state.runtime, LangGraphRuntime)
    assert graph_state.runtime.adapter.__class__.__name__ == "LangGraphRuntimeAdapter"


def test_default_deployment_reports_the_graph_path_as_inactive(harness_env: Path) -> None:
    """The durable graph is only the live path when a team planner is configured.

    Without one, ``default_team_plan`` is the sentinel meaning "no planner", the
    guard in ``_process_message`` returns before ``_invoke_graph``, and no checkpoint
    is ever written for an ordinary turn. Reporting otherwise would be a false claim.
    """

    import os

    from punty.api.app import team_planner
    from punty.config import get_settings
    from punty.runtime.plan import default_team_plan

    get_settings.cache_clear()
    settings = get_settings()
    assert settings.team_planner == "none"
    assert team_planner(settings) is default_team_plan

    os.environ["PUNTY_TEAM_PLANNER"] = "default_team"
    try:
        get_settings.cache_clear()
        configured = team_planner(get_settings())
        assert configured is not default_team_plan
    finally:
        os.environ.pop("PUNTY_TEAM_PLANNER", None)
        get_settings.cache_clear()


async def test_configured_planner_makes_the_durable_graph_the_live_path(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: an ordinary execute turn reaches the graph and writes checkpoints."""

    monkeypatch.setenv("PUNTY_RUNTIME", "langgraph")
    monkeypatch.setenv("PUNTY_TEAM_PLANNER", "default_team")
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    state = build_state()
    state.control.seed_definitions()
    try:
        assert state.runtime.planner is not default_team_plan
        run = await _new_run(state, "configured planner run")
        await state.runtime.process_message(run.id, "Build the execution broker.", "execute")

        kinds = _kinds(state, run.id)
        assert "graph.compiled" in kinds
        assert "checkpoint.created" in kinds
        assert state.store.list_checkpoints(run.id)
        assert state.store.get_run(run.id).state.value == "interrupted"
    finally:
        await state.runtime.close()


async def test_langgraph_runtime_uses_live_ceiling_for_post_startup_connector(
    graph_state,
) -> None:
    async def handler(**_: object) -> dict[str, bool]:
        return {"ok": True}

    graph_state.tool_platform.register_handler("runtime.live", handler)
    connection = graph_state.tool_platform.create_connection(
        ToolConnectionCreate(
            name="Runtime live connection",
            provider="runtime-test",
            transport="native",
            authorities={ToolAuthority.READ},
        )
    )
    tool = ToolManifest(
        name="runtime.live_read",
        version="1.0.0",
        title="Runtime live read",
        description="Verify runtime authority added after application startup.",
        source="test",
        input_schema={
            "type": "object",
            "required": ["connection_id"],
            "properties": {"connection_id": {"type": "string"}},
            "additionalProperties": False,
        },
        output_schema={
            "type": "object",
            "required": ["ok"],
            "properties": {"ok": {"type": "boolean"}},
            "additionalProperties": False,
        },
        execution_backend="connector",
        side_effect="external_read",
        idempotency="idempotent",
        retry_safe=True,
        timeout_seconds=10,
        network_scope={"profile": "allowlisted"},
        adapter="runtime.live",
        required_authority=ToolAuthority.READ,
        metadata={"connection_required": True},
    )
    graph_state.tool_platform.create_package(
        ToolPackageCreate(name="runtime-live", version="1.0.0", manifests=[tool])
    )
    definition = graph_state.agent_registry.register(
        {
            **builtins()[0],
            "name": "runtime-live-agent",
            "title": "Runtime live agent",
            "capabilities": {
                **builtins()[0]["capabilities"],
                "tools": [tool.name],
                "connection_ids": [connection.id],
                "maximum_side_effect": "external_read",
            },
            "workspace": {
                **builtins()[0]["workspace"],
                "network_profile": "connection_allowlist",
            },
            "delegation": {**builtins()[0]["delegation"], "may_spawn": False},
        }
    )
    workspace = await graph_state.control.create_workspace(WorkspaceCreate(name="runtime-live"))
    run = await graph_state.control.create_run(
        workspace.id,
        RunCreate(title="Runtime live", root_agent_definition_id=definition["id"]),
    )
    compiled = await graph_state.runtime.ensure_root_agent(run, "corr_runtime_live")

    assert graph_state.runtime.operator_grants is graph_state.policy.global_ceiling
    assert tool.name in compiled.grants.tools
    assert connection.id in compiled.grants.connection_ids
    result = await graph_state.tool_broker.invoke(
        ToolRequest(
            tool_call_id=new_id("toolcall"),
            workspace_id=workspace.id,
            run_id=run.id,
            agent_instance_id=compiled.instance.id,
            tool_name=tool.name,
            arguments={"connection_id": connection.id},
            correlation_id="corr_runtime_live_tool",
        ),
        compiled.grants,
    )
    assert result["result"]["structured_value"] == {"ok": True}


async def test_default_execute_turn_does_not_materialize_the_demo_team(graph_state) -> None:
    run = await _new_run(graph_state, "ordinary execute")

    await graph_state.runtime.process_message(
        run.id, "Summarize the current request without creating a team.", "execute"
    )

    assert graph_state.store.list_tasks(run.id) == []
    assert graph_state.store.list_approvals(run_id=run.id) == []
    kinds = _kinds(graph_state, run.id)
    assert "agent.message_sent" in kinds
    assert "turn.completed" in kinds
    assert "plan.created" not in kinds
    assert "graph.compiled" not in kinds


def test_unknown_runtime_name_is_rejected(
    harness_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PUNTY_RUNTIME", "something-else")
    from punty.config import get_settings

    get_settings.cache_clear()
    from punty.api.app import build_state

    with pytest.raises(RuntimeError, match="Unknown PUNTY_RUNTIME"):
        build_state()


# --------------------------------------------------------------------------------------
# end to end through the graph
# --------------------------------------------------------------------------------------
async def test_graph_run_interrupts_for_approval_then_completes(graph_state) -> None:
    _enable_execution_broker_fixture(graph_state.runtime)
    run = await _new_run(graph_state)
    await graph_state.runtime.process_message(run.id, "Build the execution broker.", "execute")

    assert graph_state.store.get_run(run.id).state.value == "interrupted"
    approvals = graph_state.store.list_approvals(run_id=run.id)
    assert len(approvals) == 1
    kinds = _kinds(graph_state, run.id)
    for expected in (
        "graph.compiled",
        "graph.node_started",
        "graph.node_completed",
        "checkpoint.created",
        "approval.requested",
        "run.interrupted",
        "graph.interrupted",
        "agent.instance_waiting",
    ):
        assert expected in kinds, expected
    assert graph_state.journal.verify_chain(run.id) == (True, None)

    await graph_state.control.decide_approval(approvals[0].id, ApprovalDecision(decision="approve"))

    assert graph_state.store.get_run(run.id).state.value == "completed"
    assert all(task.state.value == "completed" for task in graph_state.store.list_tasks(run.id))
    kinds = _kinds(graph_state, run.id)
    for expected in (
        "approval.decided",
        "checkpoint.restored",
        "run.resumed",
        "graph.resumed",
        "team.completed",
        "run.completed",
    ):
        assert expected in kinds, expected
    assert graph_state.journal.verify_chain(run.id) == (True, None)
    assert set(kinds) <= graph_state.vocabulary.kinds


async def test_graph_approval_resume_rechecks_archived_workspace_authority(
    graph_state,
) -> None:
    run = await _new_run(graph_state, "archived approval")
    approval = graph_state.store.create_approval(
        run.workspace_id,
        run.id,
        "runtime-test",
        "Resume the graph",
        "Resume one exact graph continuation.",
        {
            "actor_type": "operator",
            "actor_id": "user_local",
            "action": "runtime.resume",
            "resource": f"run:{run.id}",
            "approval_scope": "once",
            "approval_duration": "single_runtime_continuation",
        },
        continuation_kind="runtime",
        continuation_id=f"graph:{run.id}",
    )
    graph_state.store.decide_approval(approval.id, True, "approved", "once")
    graph_state.store.update_workspace(run.workspace_id, state=WorkspaceState.ARCHIVED)
    sequence_before = graph_state.store.latest_event_sequence(run.id)

    with pytest.raises(PolicyDenied, match="archived workspaces"):
        await graph_state.runtime.resume_after_approval(approval.id)

    assert graph_state.store.latest_event_sequence(run.id) == sequence_before
    assert graph_state.store.get_run(run.id).state == run.state


async def test_graph_run_uses_both_attachment_modes(graph_state) -> None:
    _enable_execution_broker_fixture(graph_state.runtime)
    run = await _new_run(graph_state)
    await graph_state.runtime.process_message(run.id, "Build the execution broker.", "execute")
    nodes = {
        event.payload.get("node")
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "graph.node_started"
    }
    assert "execute_agent" in nodes, "tool-wrapped subagent branch did not run"
    assert {"child_prepare", "child_act"} <= nodes, "dynamic subgraph branch did not run"


async def test_reasoning_effort_is_stable_across_causal_graph_branches(graph_state) -> None:
    class CapturingNativeProvider(FakeModelProvider):
        name = "graph-native"

        def __init__(self) -> None:
            self.requests: list[ModelRequest] = []

        async def invoke(self, entry: ModelCatalogEntry, request: ModelRequest) -> ModelResponse:
            self.requests.append(request)
            return await super().invoke(entry, request)

    provider = CapturingNativeProvider()
    graph_state.models.register_provider(provider)
    graph_state.models.register_model(
        ModelCatalogEntry(
            provider=provider.name,
            model="reasoner",
            profiles={
                "logical/general",
                "logical/reasoning-large",
                "logical/reasoning-medium",
                "logical/coding-large",
            },
            capabilities={"tools", "reasoning"},
            context_tokens=128_000,
            priority=0,
            metadata={
                "reasoning_control": "test_native",
                "reasoning_efforts": ["low"],
            },
        )
    )
    _enable_execution_broker_fixture(graph_state.runtime)
    run = await _new_run(graph_state, "stable native reasoning")
    graph_state.store.update_run_model_profile(run.id, run.model_profile, "graph-native:reasoner")
    await graph_state.runtime.process_message(
        run.id, "Build the execution broker.", "execute", reasoning_effort="low"
    )
    assert len(provider.requests) > 1, "fixture did not execute child model branches"
    assert {request.reasoning_effort for request in provider.requests} == {"low"}


# --------------------------------------------------------------------------------------
# capability attenuation
# --------------------------------------------------------------------------------------
async def test_child_requesting_more_than_the_parent_holds_is_refused(graph_state) -> None:
    runtime = graph_state.runtime
    run = await _new_run(graph_state)
    root = await runtime.ensure_root_agent(run, "corr_attenuation")
    assert "shell.exec" not in root.grants.tools

    request = ChildAgentRequest(
        name="over-reaching-child",
        purpose="Attempt to obtain a capability the parent does not hold.",
        base_template="worker-engineer",
        requested_tools=frozenset({"workspace.read", "shell.exec"}),
        requested_side_effect="workspace_write",
    )
    with pytest.raises(CapabilityEscalation) as caught:
        await runtime.spawner.spawn(
            run_id=run.id,
            parent=root,
            request=request,
            workspace_grants=runtime.workspace_grants,
            operator_grants=runtime.operator_grants,
            correlation_id="corr_attenuation",
        )
    assert "shell.exec" in str(caught.value)
    assert [item.dimension for item in caught.value.escalations] == ["tools"]

    names = {instance.name for instance in graph_state.store.list_agent_instances(run.id)}
    assert "over-reaching-child" not in names
    kinds = _kinds(graph_state, run.id)
    assert "agent.proposed" in kinds
    assert "agent.rejected" in kinds
    assert graph_state.journal.verify_chain(run.id) == (True, None)


@pytest.mark.parametrize(
    ("field", "value", "dimension"),
    [
        ("requested_network", True, "allow_network"),
        ("requested_side_effect", "external_write", "max_side_effect"),
        ("requested_max_children", 99, "max_children"),
    ],
)
async def test_every_escalation_dimension_is_refused(graph_state, field, value, dimension) -> None:
    runtime = graph_state.runtime
    run = await _new_run(graph_state)
    root = await runtime.ensure_root_agent(run, "corr_dimension")
    kwargs = {
        "name": "dimension-child",
        "purpose": "Probe one escalation dimension.",
        "base_template": "interface-architect",
        "requested_tools": frozenset({"workspace.read"}),
        field: value,
    }
    with pytest.raises(CapabilityEscalation) as caught:
        await runtime.spawner.spawn(
            run_id=run.id,
            parent=root,
            request=ChildAgentRequest(**kwargs),
            workspace_grants=runtime.workspace_grants,
            operator_grants=runtime.operator_grants,
            correlation_id="corr_dimension",
        )
    assert dimension in {item.dimension for item in caught.value.escalations}


async def test_grandchild_cannot_regain_delegation_the_child_lost(graph_state) -> None:
    """Attenuation is transitive: a leaf child cannot hand out spawn authority."""
    runtime = graph_state.runtime
    run = await _new_run(graph_state)
    root = await runtime.ensure_root_agent(run, "corr_depth")
    child = await runtime.spawner.spawn(
        run_id=run.id,
        parent=root,
        request=ChildAgentRequest(
            name="leaf-child",
            purpose="A leaf agent with no delegation authority.",
            base_template="interface-architect",
            requested_tools=frozenset({"workspace.read"}),
            requested_may_spawn=False,
        ),
        workspace_grants=runtime.workspace_grants,
        operator_grants=runtime.operator_grants,
        correlation_id="corr_depth",
    )
    assert child.grants.may_spawn_agents is False

    with pytest.raises(CapabilityEscalation) as caught:
        await runtime.spawner.spawn(
            run_id=run.id,
            parent=child,
            request=ChildAgentRequest(
                name="grandchild",
                purpose="Try to spawn from a leaf.",
                base_template="interface-architect",
                requested_tools=frozenset({"workspace.read"}),
                requested_may_spawn=True,
                requested_max_children=2,
            ),
            workspace_grants=runtime.workspace_grants,
            operator_grants=runtime.operator_grants,
            correlation_id="corr_depth",
        )
    dimensions = {item.dimension for item in caught.value.escalations}
    assert "may_spawn_agents" in dimensions
    assert "parent_may_spawn_agents" in dimensions
    names = {instance.name for instance in graph_state.store.list_agent_instances(run.id)}
    assert "grandchild" not in names


async def test_permitted_child_is_attenuated_not_broadened(graph_state) -> None:
    runtime = graph_state.runtime
    run = await _new_run(graph_state)
    root = await runtime.ensure_root_agent(run, "corr_ok")
    child = await runtime.spawner.spawn(
        run_id=run.id,
        parent=root,
        request=ChildAgentRequest(
            name="bounded-child",
            purpose="Read the workspace only.",
            base_template="interface-architect",
            requested_tools=frozenset({"workspace.read", "workspace.list"}),
            requested_side_effect="read_only",
        ),
        workspace_grants=runtime.workspace_grants,
        operator_grants=runtime.operator_grants,
        correlation_id="corr_ok",
    )
    assert child.grants.tools == {"workspace.read", "workspace.list"}
    assert child.grants.tools < root.grants.tools
    assert child.grants.max_side_effect == "read_only"
    assert child.grants.allow_network is False
    assert child.grants.may_spawn_agents is False
    assert child.instance.parent_agent_instance_id == root.instance.id
    kinds = _kinds(graph_state, run.id)
    assert "capability.grant_computed" in kinds
    assert "agent.rejected" not in kinds


# --------------------------------------------------------------------------------------
# parallel branch failure and partial resume
# --------------------------------------------------------------------------------------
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


async def test_failed_branch_resumes_without_rerunning_successful_branches(graph_state) -> None:
    runtime = graph_state.runtime
    runtime.planner = _flaky_plan_factory("unlock.txt")
    run = await _new_run(graph_state, "fan out")

    with pytest.raises(BranchExecutionError) as failure:
        await runtime.process_message(run.id, "Run three parallel branches.", "execute")

    tasks = {task.title: task for task in graph_state.store.list_tasks(run.id)}
    assert failure.value.task_id == tasks["branch-beta"].id
    assert tasks["branch-alpha"].state.value == "completed"
    assert tasks["branch-gamma"].state.value == "completed"
    assert tasks["branch-beta"].state.value == "failed"
    assert graph_state.store.get_run(run.id).state.value == "interrupted"
    kinds = _kinds(graph_state, run.id)
    assert "task.failed" in kinds
    assert "graph.node_failed" in kinds

    # Repair the precondition the failing branch depends on, then resume the thread.
    beta_workspace = Path(
        graph_state.store.get_agent_instance(
            tasks["branch-beta"].assignee_agent_instance_id
        ).workspace_path
    )
    (beta_workspace / "unlock.txt").write_text("unlocked\n", encoding="utf-8")

    sequence_before_resume = graph_state.journal.latest_sequence(run.id)
    await runtime.resume_thread(run.id)

    def _after_resume(kind: str, node: str | None = None) -> list[str]:
        return [
            event.task_id
            for event in graph_state.journal.list(
                run.id, after_sequence=sequence_before_resume, limit=10_000
            )
            if event.event_kind == kind and (node is None or event.payload.get("node") == node)
        ]

    # ``graph.node_started`` measures *dispatch*: LangGraphRuntimeAdapter emits it
    # before it calls the agent runner. On its own it cannot tell "the failed branch
    # re-ran and succeeded" from "the failed branch was short-circuited and a success
    # was fabricated for it" — under a re-entry guard whose predicate is widened to
    # swallow FAILED tasks, this assertion is satisfied while beta never runs. So it
    # is kept for what it does measure, and the branch's actual work is asserted
    # separately below.
    assert _after_resume("graph.node_started", "execute_agent") == [tasks["branch-beta"].id], (
        "only the failed branch may be re-dispatched after resume"
    )

    # What the branch actually did. ``task.started`` is emitted by _run_branch itself,
    # after the re-entry guard and after the cancellation check, so it is present only
    # if the branch really re-executed.
    assert _after_resume("task.started") == [tasks["branch-beta"].id], (
        "the repaired branch was re-dispatched but never re-ran: its result was "
        "replayed rather than recomputed, so the operator's repair was discarded"
    )
    assert _after_resume("task.completed") == [tasks["branch-beta"].id]
    assert _after_resume("task.failed") == []

    # And it is genuinely repaired in the authoritative table, not merely reported as
    # such in the joined graph state.
    final_states = {
        title: graph_state.store.get_task(task.id).state.value for title, task in tasks.items()
    }
    assert final_states == {
        "branch-alpha": "completed",
        "branch-beta": "completed",
        "branch-gamma": "completed",
    }

    all_starts = [
        event.task_id
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "graph.node_started" and event.payload.get("node") == "execute_agent"
    ]
    assert all_starts.count(tasks["branch-alpha"].id) == 1
    assert all_starts.count(tasks["branch-gamma"].id) == 1
    assert all_starts.count(tasks["branch-beta"].id) == 2

    # The successful branches were never re-entered at all, so there is exactly one
    # execution of each on the record.
    all_task_starts = [
        event.task_id
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "task.started"
    ]
    assert all_task_starts.count(tasks["branch-alpha"].id) == 1
    assert all_task_starts.count(tasks["branch-gamma"].id) == 1
    assert all_task_starts.count(tasks["branch-beta"].id) == 2

    approvals = graph_state.store.list_approvals(run_id=run.id)
    assert len(approvals) == 1
    await graph_state.control.decide_approval(approvals[0].id, ApprovalDecision(decision="approve"))
    await runtime.resume_after_approval(approvals[0].id)
    assert graph_state.store.get_run(run.id).state.value == "completed"
    assert graph_state.journal.verify_chain(run.id) == (True, None)


# --------------------------------------------------------------------------------------
# cancellation
# --------------------------------------------------------------------------------------
async def test_cancellation_stops_the_graph_and_records_it(graph_state) -> None:
    runtime = graph_state.runtime
    _enable_execution_broker_fixture(runtime)
    run = await _new_run(graph_state, "cancelled run")
    runtime.request_cancellation(run.id, "operator cancelled the run")
    await runtime.process_message(run.id, "Build the execution broker.", "execute")
    assert graph_state.store.get_run(run.id).state.value == "cancelled"
    kinds = _kinds(graph_state, run.id)
    assert "run.cancelled" in kinds
    assert "task.cancelled" in kinds
    assert "run.completed" not in kinds
    assert graph_state.journal.verify_chain(run.id) == (True, None)


# --------------------------------------------------------------------------------------
# durable restart
# --------------------------------------------------------------------------------------
def _run_phase(root: Path, *args: str) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    env["PUNTY_REPO_ROOT"] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, str(PHASE_SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=300,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_approval_interrupt_survives_a_real_process_restart(tmp_path: Path) -> None:
    """The strongest durability claim: no shared process, no graceful shutdown.

    Phase 1 runs to the approval interrupt and is terminated with ``os._exit``. Phase 2 is
    a cold interpreter that rebuilds the graph from the checkpoints held in the authority
    store, applies the operator decision, and drives the run to ``completed``.
    """
    root = tmp_path / "restart"
    root.mkdir()

    started = _run_phase(root, "start", str(root))
    assert started["reached_interrupt"] is True
    assert started["run_state"] == "interrupted"
    assert started["approval_state"] == "pending"
    assert started["chain_valid"] is True

    # Graph state is run state: it is written into the authority database, not a
    # side file that could diverge from the lifecycle it is supposed to resume.
    authority_db = root / "data" / "harness.db"
    assert authority_db.exists()
    assert not (root / "data" / "checkpoints.sqlite").exists()
    with sqlite3.connect(authority_db) as connection:
        stored = connection.execute(
            "SELECT count(*) FROM graph_checkpoints WHERE thread_id=?",
            (started["run_id"],),
        ).fetchone()[0]
    assert stored > 0

    resumed = _run_phase(root, "resume", str(root), started["run_id"], started["approval_id"])
    assert resumed["pid"] != started["pid"], "the two phases must be different processes"
    assert resumed["completed"] is True
    assert resumed["run_state"] == "completed"
    assert all(task["state"] == "completed" for task in resumed["tasks"]), resumed["tasks"]
    assert all(agent["state"] == "completed" for agent in resumed["agents"]), resumed["agents"]
    assert resumed["chain_valid"] is True

    after = resumed["events_after_resume"]
    assert "checkpoint.restored" in after
    assert "graph.resumed" in after
    assert "run.completed" in after
    # The fan-out supersteps are behind the checkpoint: only the review/finish tail reruns.
    assert set(resumed["nodes_after_resume"]) <= {"review", "finish"}, resumed["nodes_after_resume"]


# --------------------------------------------------------------------------------------
# canonical event correctness (run lifecycle and causal links)
# --------------------------------------------------------------------------------------
async def test_graph_run_started_is_emitted_once_and_later_turns_resume(
    graph_state,
) -> None:
    """``run.started`` marks created -> running, not "a turn was dispatched"."""

    run = await _new_run(graph_state, "lifecycle once")
    await graph_state.runtime.process_message(run.id, "First turn.", "discuss")
    await graph_state.runtime.process_message(run.id, "Second turn.", "discuss")
    await graph_state.runtime.process_message(run.id, "Third turn.", "discuss")

    kinds = _kinds(graph_state, run.id)
    assert kinds.count("run.started") == 1, kinds
    assert kinds.count("run.resumed") == 2, kinds
    assert kinds.index("run.started") < kinds.index("run.resumed")
    assert graph_state.journal.verify_chain(run.id) == (True, None)


async def test_graph_turn_events_are_causally_traversable(graph_state) -> None:
    run = await _new_run(graph_state, "causal traversal")
    await graph_state.runtime.process_message(run.id, "First turn.", "discuss")

    events = graph_state.journal.list(run.id, limit=10_000)
    by_id = {event.event_id: event for event in events}
    first: dict[str, object] = {}
    for event in events:
        first.setdefault(event.event_kind, event)

    created = first["run.created"]
    started = first["run.started"]
    turn_started = first["turn.started"]
    assert started.causation_id == created.event_id
    assert turn_started.causation_id == started.event_id

    for kind in (
        "agent.validated",
        "agent.instance_created",
        "agent.instance_started",
        "context.manifest_created",
        "turn.completed",
    ):
        event = first.get(kind)
        assert event is not None, kind
        assert event.causation_id is not None, kind
        cursor = event
        seen: set[str] = set()
        while cursor.causation_id is not None:
            assert cursor.event_id not in seen, f"causal cycle reaching {kind}"
            seen.add(cursor.event_id)
            cursor = by_id[cursor.causation_id]
        assert cursor.event_id == created.event_id, kind


async def test_graph_run_has_no_dangling_causation_reference(graph_state) -> None:
    """A causation_id that is not an event id cannot be traversed at all."""

    _enable_execution_broker_fixture(graph_state.runtime)
    run = await _new_run(graph_state, "no dangling refs")
    await graph_state.runtime.process_message(run.id, "Build the execution broker.", "execute")
    approvals = graph_state.store.list_approvals(run_id=run.id)
    if approvals:
        await graph_state.control.decide_approval(
            approvals[0].id, ApprovalDecision(decision="approve")
        )

    events = graph_state.journal.list(run.id, limit=100_000)
    known = {event.event_id for event in events}
    dangling = [
        (event.event_kind, event.causation_id)
        for event in events
        if event.causation_id is not None and event.causation_id not in known
    ]
    assert dangling == []
    assert any(event.causation_id is not None for event in events)
    assert graph_state.journal.verify_chain(run.id) == (True, None)


async def test_graph_cancellation_links_back_to_the_operator_request(graph_state) -> None:
    run = await _new_run(graph_state, "cancel causation")
    await graph_state.control.cancel_run(run.id)

    events = graph_state.journal.list(run.id, limit=10_000)
    requested = next(event for event in events if event.event_kind == "run.cancel_requested")
    cancelled = next(event for event in events if event.event_kind == "run.cancelled")
    assert cancelled.causation_id == requested.event_id


async def test_turn_causation_survives_a_lost_in_memory_cache(graph_state) -> None:
    """Recovery: a restarted process holds no handle on the turn's start event.

    Causation must be resolvable from the durable journal, not from a runtime cache,
    or every event appended after a restart silently loses its causal parent.
    """

    runtime = graph_state.runtime
    run = await _new_run(graph_state, "causation recovery")
    await runtime.process_message(run.id, "First turn.", "discuss")

    turn_started = next(
        event
        for event in graph_state.journal.list(run.id, limit=10_000)
        if event.event_kind == "turn.started"
    )
    assert turn_started.turn_id is not None

    # Simulate the cold process: nothing cached, only the store and the journal.
    runtime._turn_event_ids.clear()
    assert runtime._turn_causation(run.id, turn_started.turn_id) == turn_started.event_id
    assert runtime._turn_causation(run.id, None) is None
    assert runtime._turn_causation(run.id, "turn_does_not_exist") is None


@pytest.mark.asyncio
async def test_capabilities_do_not_claim_a_graph_path_that_no_turn_exercises(
    harness_env, monkeypatch
) -> None:
    """The advertised capability must match what a fresh turn actually does.

    A previous build reported the durable graph as working while `build_runtime`
    passed no planner, so the guard short-circuited and no checkpoint was ever
    written. Nothing detected it, because no test asserted that an advertised
    capability corresponds to an exercised code path. This pins the negative half:
    with no planner configured, the capability must say so.
    """
    from punty.api.app import langgraph_runtime_available
    from punty.api.routers.core import capabilities
    from punty.config import get_settings

    monkeypatch.setenv("PUNTY_RUNTIME", "langgraph")
    monkeypatch.delenv("PUNTY_TEAM_PLANNER", raising=False)
    get_settings.cache_clear()
    try:
        if not langgraph_runtime_available():
            pytest.skip("the optional LangGraph dependency group is not installed")
        from punty.api.app import build_state

        state = build_state()
        view = await capabilities(state)
        assert view.features["durable_graph_path_active"] is False, (
            "capabilities advertise the durable graph path while no planner is "
            "configured, so no fresh turn can reach it"
        )
        # The checkpointer itself still works; that is a separate claim.
        assert view.features["durable_graph_checkpoints"] is True
    finally:
        get_settings.cache_clear()
