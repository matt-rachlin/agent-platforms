"""Two-process restart harness for the LangGraph runtime.

Each phase runs as its own OS process. Phase 1 is killed with ``os._exit`` while the
approval is still pending, so nothing is flushed on the way out; phase 2 starts from a
cold interpreter that shares no object, connection, or cache with it.

Usage:
    python graph_restart_phase.py start   <root>
    python graph_restart_phase.py resume  <root> <run_id> <approval_id>
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path


def configure(root: Path, repo: Path) -> None:
    os.environ.update(
        PUNTY_DATA_DIR=str(root / "data"),
        PUNTY_WORKSPACE_ROOT=str(root / "workspaces"),
        PUNTY_ARTIFACT_ROOT=str(root / "artifacts"),
        PUNTY_DB_URL=f"sqlite:///{root / 'data' / 'harness.db'}",
        PUNTY_DEMO_SEED="false",
        PUNTY_RUNTIME="langgraph",
        PUNTY_FAKE_MODEL_ENABLED="true",
        OLLAMA_MODEL="",
        PUNTY_SCHEMA_DIR=str(repo / "schemas"),
        PUNTY_EXAMPLES_DIR=str(repo / "examples"),
        PUNTY_STATIC_APP_DIR=str(repo / "apps" / "static-demo"),
    )


async def wait_for(predicate, timeout: float = 60.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return False


async def start(root: Path) -> dict[str, object]:
    from punty.api.app import build_state
    from punty.domain import RunCreate, WorkspaceCreate

    state = build_state()
    state.control.seed_definitions()
    from punty.runtime.plan import default_team_plan

    state.runtime.planner = lambda plan_run, goal: default_team_plan(plan_run, goal)
    workspace = await state.control.create_workspace(WorkspaceCreate(name="restart"))
    run = await state.control.create_run(
        workspace.id,
        RunCreate(
            title="Build execution broker",
            initial_message="Implement the execution broker behind stable interfaces.",
            root_agent="root-architect",
        ),
    )
    reached = await wait_for(lambda: bool(state.store.list_approvals(run_id=run.id)))
    approvals = state.store.list_approvals(run_id=run.id)
    return {
        "pid": os.getpid(),
        "run_id": run.id,
        "workspace_id": workspace.id,
        "approval_id": approvals[0].id if approvals else None,
        "approval_state": approvals[0].state.value if approvals else None,
        "run_state": state.store.get_run(run.id).state.value,
        "reached_interrupt": reached,
        "max_sequence": state.journal.latest_sequence(run.id),
        "chain_valid": state.journal.verify_chain(run.id)[0],
    }


async def resume(root: Path, run_id: str, approval_id: str) -> dict[str, object]:
    from punty.api.app import build_state
    from punty.domain import ApprovalDecision

    state = build_state()
    before = state.journal.latest_sequence(run_id)
    await state.control.decide_approval(approval_id, ApprovalDecision(decision="approve"))
    completed = await wait_for(lambda: state.store.get_run(run_id).state.value == "completed")
    after_events = [
        {"kind": event.event_kind, "payload": event.payload}
        for event in state.journal.list(run_id, after_sequence=before, limit=10_000)
    ]
    result = {
        "pid": os.getpid(),
        "run_state": state.store.get_run(run_id).state.value,
        "completed": completed,
        "tasks": [
            {"title": task.title, "state": task.state.value}
            for task in state.store.list_tasks(run_id)
        ],
        "agents": [
            {"name": agent.name, "state": agent.state.value}
            for agent in state.store.list_agent_instances(run_id)
        ],
        "sequence_before_resume": before,
        "events_after_resume": [event["kind"] for event in after_events],
        "nodes_after_resume": sorted(
            {
                str(event["payload"].get("node"))
                for event in after_events
                if event["kind"] == "graph.node_started"
            }
        ),
        "chain_valid": state.journal.verify_chain(run_id)[0],
    }
    await state.runtime.close()
    return result


def main() -> None:
    phase = sys.argv[1]
    root = Path(sys.argv[2])
    repo = Path(os.environ["PUNTY_REPO_ROOT"])
    configure(root, repo)
    if phase == "start":
        payload = asyncio.run(start(root))
        sys.stdout.write(json.dumps(payload))
        sys.stdout.flush()
        # Hard exit: no graceful shutdown, no checkpointer close, no flush hook.
        # Anything the next process can read was durable at commit time.
        os._exit(0)
    elif phase == "resume":
        payload = asyncio.run(resume(root, sys.argv[3], sys.argv[4]))
        sys.stdout.write(json.dumps(payload))
        sys.stdout.flush()
    else:  # pragma: no cover - guarded by the caller
        raise SystemExit(f"unknown phase {phase!r}")


if __name__ == "__main__":
    main()
