"""Adapter-parity, optimistic concurrency, hash chain and restart behaviour.

Every test in this module runs twice: once against SQLite (always) and once
against PostgreSQL (skipped when no server is reachable).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from punty.domain import AgentState, ApprovalState, RunState, TaskState, WorkspaceState
from punty.errors import Conflict, NotFound
from punty.events import chain
from punty.store.base import OUTBOX_PENDING, SqlStore
from tests.store_helpers import append, journal_for, seed_run


def test_adapter_round_trips_every_aggregate(any_store: SqlStore) -> None:
    store = any_store
    workspace = store.create_workspace("parity", "/tmp/parity")
    workspace = store.update_workspace(workspace.id, name="renamed", state=WorkspaceState.ARCHIVED)
    assert workspace.name == "renamed"
    assert workspace.state is WorkspaceState.ARCHIVED
    assert workspace.version == 2
    workspace = store.update_workspace(workspace.id, state=WorkspaceState.ACTIVE)
    run = store.create_run(workspace.id, "parity run", "root-architect", "logical/general", 3.5)
    assert store.get_run(run.id).budget_usd == 3.5
    assert [item.id for item in store.list_runs(workspace.id)] == [run.id]

    task = store.create_task(run.id, "write tests", "prove it", 1)
    assert store.list_tasks(run.id)[0].title == "write tests"

    definition = {
        "name": "root-architect",
        "title": "Root Architect",
        "description": "plans work",
        "source": "builtin",
        "version": "1.0.0",
    }
    stored = store.upsert_agent_definition(definition, "sha256:abc")
    agent = store.create_agent_instance(
        run.id, stored["id"], "root-architect", "Root Architect", "logical/general", ["fs.read"]
    )
    assert store.get_effective_grants(agent.id) == {"fs.read"}

    team = store.create_team_instance(
        run.id, "supervisor", agent.id, [agent.id], {"topology": "supervisor"}
    )
    assert store.list_team_instances(run.id)[0].id == team.id

    message = store.create_agent_message(
        workspace_id=workspace.id,
        run_id=run.id,
        sender_agent_instance_id=agent.id,
        recipient_agent_instance_id=None,
        message_type="inform",
        content="hello",
        refs=[],
        correlation_id="corr_test",
    )
    assert store.deliver_agent_message(message.id).delivered_at is not None

    approval = store.create_approval(
        workspace.id, run.id, "tool", "Approve", "summary", {"tool": "shell"}
    )
    assert store.decide_approval(approval.id, True, "ok", "once").state is ApprovalState.APPROVED

    artifact = store.create_artifact_record(
        workspace.id,
        run.id,
        "out.txt",
        "text/plain",
        "sha256:1",
        12,
        "/tmp/out.txt",
        {"origin": "test"},
    )
    assert store.list_artifacts(workspace.id, run.id)[0].id == artifact.id

    memory = store.create_memory_item(
        workspace.id, "project", "semantic", "postgres is authoritative", {}, []
    )
    assert store.search_memory(workspace.id, "authoritative")[0]["id"] == memory["id"]

    store.create_execution_job(
        {
            "execution_id": "exec_1",
            "workspace_id": workspace.id,
            "run_id": run.id,
            "agent_instance_id": agent.id,
            "tool_call_id": "toolcall_1",
            "tool_name": "shell",
            "backend": "local_dev",
        }
    )
    store.update_execution_job("exec_1", "succeeded", {"exit_code": 0})
    job = store.list_execution_jobs(run.id)[0]
    assert job["state"] == "succeeded"
    assert job["result"] == {"exit_code": 0}

    store.put_idempotent_response("runs.create", "key-1", {"id": run.id})
    store.put_idempotent_response("runs.create", "key-1", {"id": "other"})
    assert store.get_idempotent_response("runs.create", "key-1") == {"id": run.id}

    manifest = {
        "context_id": "ctx_1",
        "workspace_id": workspace.id,
        "run_id": run.id,
        "agent_instance_id": agent.id,
        "model_profile": "logical/general",
        "created_at": "2026-08-09T00:00:00Z",
        "items": [],
    }
    store.create_context_manifest(manifest)
    assert store.list_context_manifests(run.id)[0]["context_id"] == "ctx_1"

    assert store.update_task_state(task.id, TaskState.COMPLETED).state is TaskState.COMPLETED
    assert store.update_agent_state(agent.id, AgentState.COMPLETED).state is AgentState.COMPLETED


def test_optimistic_version_check_rejects_a_stale_writer(any_store: SqlStore) -> None:
    store = any_store
    _, run_id = seed_run(store)
    first = store.get_run(run_id)
    assert first.version == 1

    updated = store.update_run_state(run_id, RunState.RUNNING, expected_version=1)
    assert updated.state is RunState.RUNNING
    assert updated.version == 2

    with pytest.raises(Conflict):
        store.update_run_state(run_id, RunState.COMPLETED, expected_version=1)
    assert store.get_run(run_id).state is RunState.RUNNING


def test_optimistic_version_check_on_tasks_and_agents(any_store: SqlStore) -> None:
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(run_id, "t", "", 1)
    store.update_task_state(task.id, TaskState.RUNNING, expected_version=task.version)
    with pytest.raises(Conflict):
        store.update_task_state(task.id, TaskState.COMPLETED, expected_version=task.version)

    definition = store.upsert_agent_definition(
        {
            "name": "worker",
            "title": "Worker",
            "description": "d",
            "source": "builtin",
            "version": "1.0.0",
        },
        "sha256:x",
    )
    agent = store.create_agent_instance(
        run_id, definition["id"], "worker", "Worker", "logical/general", []
    )
    store.update_agent_state(agent.id, AgentState.RUNNING, expected_version=agent.version)
    with pytest.raises(Conflict):
        store.update_agent_state(agent.id, AgentState.COMPLETED, expected_version=agent.version)


@pytest.mark.parametrize(
    ("state", "assignee"),
    [
        (TaskState.QUEUED, "agentinst_assigned"),
        (TaskState.ASSIGNED, "agentinst_assigned"),
        (TaskState.RUNNING, "agentinst_assigned"),
        (TaskState.BLOCKED, "agentinst_assigned"),
    ],
)
def test_task_delete_rejects_work_that_could_be_orphaned(
    any_store: SqlStore,
    state: TaskState,
    assignee: str,
) -> None:
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(
        run_id,
        "unsafe to remove",
        "",
        1,
        state=state,
        assignee_agent_instance_id=assignee,
    )

    with pytest.raises(Conflict, match="cancel or finish active work"):
        store.delete_task(task.id)

    assert store.get_task(task.id).state is state


@pytest.mark.parametrize(
    "state",
    [TaskState.QUEUED, TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED],
)
def test_task_delete_allows_unassigned_queued_and_terminal_tasks(
    any_store: SqlStore,
    state: TaskState,
) -> None:
    store = any_store
    _, run_id = seed_run(store)
    task = store.create_task(run_id, "safe to remove", "", 1, state=state)

    removed = store.delete_task(task.id)

    assert removed.id == task.id
    assert store.list_tasks(run_id) == []


def test_hash_chain_verifies_and_detects_tampering(any_store: SqlStore) -> None:
    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    for kind in ("run.created", "run.started", "task.created", "run.completed"):
        append(journal, kind=kind, workspace_id=workspace_id, run_id=run_id, payload={"kind": kind})

    assert journal.verify_chain(run_id) == (True, None)
    events = journal.list(run_id)
    assert [event.sequence for event in events] == [1, 2, 3, 4]
    assert events[0].previous_hash is None
    assert all(events[i].previous_hash == events[i - 1].event_hash for i in range(1, len(events)))

    # Tamper with a stored payload; the digest of that row no longer matches.
    with store.transaction() as conn:
        store.execute(
            conn,
            "UPDATE events SET payload_json=? WHERE run_id=? AND sequence=2",
            (store.json_param({"tampered": True}), run_id),
        )
    valid, failed_event_id = journal.verify_chain(run_id)
    assert valid is False
    assert failed_event_id == events[1].event_id


def _assert_restart_state(store: SqlStore, run_id: str) -> None:
    journal = journal_for(store)
    assert journal.latest_sequence(run_id) == 3
    assert journal.verify_chain(run_id) == (True, None)
    assert store.count_outbox(OUTBOX_PENDING) == 3


def test_sqlite_chain_and_outbox_survive_reopening(tmp_path: Path) -> None:
    """Restart behaviour: a new store object over the same file re-reads and verifies."""
    from punty.store.sqlite import LocalStore

    sqlite_path = tmp_path / "restart.db"
    store = LocalStore(sqlite_path)
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    for kind in ("run.created", "run.started", "run.completed"):
        append(journal, kind=kind, workspace_id=workspace_id, run_id=run_id)
    del store, journal

    _assert_restart_state(LocalStore(sqlite_path), run_id)


def test_postgres_chain_and_outbox_survive_reopening(pg_database: Any) -> None:
    """Restart behaviour: a fresh pool with migrations skipped sees the same durable state."""
    from punty.store.postgres import PostgresStore

    dsn = pg_database()
    store = PostgresStore(dsn)
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)
    for kind in ("run.created", "run.started", "run.completed"):
        append(journal, kind=kind, workspace_id=workspace_id, run_id=run_id)
    store.close()

    reopened = PostgresStore(dsn, migrate=False)
    try:
        _assert_restart_state(reopened, run_id)
    finally:
        reopened.close()


def test_chain_survives_concurrent_appenders(pg_store: SqlStore) -> None:
    """Concurrent writers must not fork the chain or duplicate a sequence."""
    store = pg_store
    workspace_id, run_id = seed_run(store)

    def worker(index: int) -> None:
        journal = journal_for(store)
        append(
            journal,
            kind="graph.node_completed",
            workspace_id=workspace_id,
            run_id=run_id,
            payload={"index": index},
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(32)))

    journal = journal_for(store)
    events = journal.list(run_id, limit=1000)
    assert [event.sequence for event in events] == list(range(1, 33))
    assert journal.verify_chain(run_id) == (True, None)
    assert store.count_outbox() == 32


def test_events_written_under_sqlite_verify_when_replayed_into_postgres(
    tmp_path: Path, pg_store: SqlStore
) -> None:
    """The chain is storage independent: the digests travel with the rows."""
    from punty.store.sqlite import LocalStore

    source = LocalStore(tmp_path / "source.db")
    workspace_id, run_id = seed_run(source)
    source_journal = journal_for(source)
    for kind in ("run.created", "run.started", "task.created", "run.completed"):
        append(
            source_journal,
            kind=kind,
            workspace_id=workspace_id,
            run_id=run_id,
            payload={"kind": kind},
        )
    exported = source_journal.list(run_id, limit=1000)
    assert chain.verify_chain(exported) == (True, None)

    target = pg_store
    target.create_workspace("durability", "/tmp/durability", workspace_id=workspace_id)
    target.create_run(
        workspace_id, "durability run", "root-architect", "logical/general", 5.0, run_id=run_id
    )
    with target.transaction() as conn:
        for event in exported:
            target.execute(
                conn,
                """INSERT INTO events(
                  event_id,event_kind,event_version,sequence,occurred_at,workspace_id,run_id,turn_id,task_id,
                  agent_instance_id,aggregate_type,aggregate_id,actor_type,actor_id,correlation_id,causation_id,
                  payload_json,metadata_json,previous_hash,event_hash
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    event.event_id,
                    event.event_kind,
                    event.event_version,
                    event.sequence,
                    event.occurred_at,
                    event.workspace_id,
                    event.run_id,
                    event.turn_id,
                    event.task_id,
                    event.agent_instance_id,
                    event.aggregate.type,
                    event.aggregate.id,
                    event.actor.type,
                    event.actor.id,
                    event.correlation_id,
                    event.causation_id,
                    target.json_param(event.payload),
                    target.json_param(event.metadata),
                    event.previous_hash,
                    event.event_hash,
                ),
            )
    assert journal_for(target).verify_chain(run_id) == (True, None)


def test_workspace_chain_and_causal_lookup_are_adapter_identical(
    any_store: SqlStore,
) -> None:
    """The runless workspace chain and causal lookups behave the same on both adapters."""

    store = any_store
    workspace_id, run_id = seed_run(store)
    journal = journal_for(store)

    runless = [
        append(
            journal,
            kind="skill.definition_created",
            workspace_id=workspace_id,
            aggregate_type="skill_definition",
            aggregate_id=f"skill_chain_{index}",
        )
        for index in range(3)
    ]
    scoped = append(journal, kind="run.started", workspace_id=workspace_id, run_id=run_id)

    workspace_chain = journal.list_workspace_scoped(workspace_id, limit=1000)
    assert [event.event_id for event in workspace_chain] == [event.event_id for event in runless]
    assert all(event.run_id is None for event in workspace_chain)
    assert [event.sequence for event in workspace_chain] == [1, 2, 3]
    assert journal.latest_workspace_scoped_sequence(workspace_id) == 3
    assert journal.verify_workspace_chain(workspace_id) == (True, None)

    # The run chain is separate and unaffected by the workspace chain.
    assert journal.verify_chain(run_id) == (True, None)
    assert journal.latest_event_id(run_id, "run.started") == scoped.event_id
    assert journal.latest_event_id(run_id, "run.completed") is None

    caused = append(
        journal,
        kind="turn.started",
        workspace_id=workspace_id,
        run_id=run_id,
        aggregate_type="turn",
        aggregate_id="turn_lookup",
    )
    assert (
        journal.latest_event_id(run_id, "turn.started", aggregate_id="turn_lookup")
        == caused.event_id
    )
    assert journal.latest_event_id(run_id, "turn.started", aggregate_id="turn_absent") is None

    with store.transaction() as conn:
        store.execute(
            conn,
            "UPDATE events SET payload_json=? WHERE workspace_id=? AND run_id IS NULL "
            "AND sequence=2",
            (store.json_param({"tampered": True}), workspace_id),
        )
    valid, failed_event_id = journal.verify_workspace_chain(workspace_id)
    assert valid is False
    assert failed_event_id == runless[1].event_id
    # Tampering with the workspace chain does not implicate the run chain.
    assert journal.verify_chain(run_id) == (True, None)


def test_tool_continuation_lease_statements_are_valid_sql_on_both_adapters(
    any_store: SqlStore,
) -> None:
    """Pin the continuation lease SQL against PostgreSQL, not just SQLite.

    `finish_tool_continuation` and `mark_tool_continuation_indeterminate` used a
    `(? IS NULL OR continuation_lease_owner=?)` predicate. PostgreSQL cannot infer a
    type for a bare parameter in that position and rejects the statement outright with
    IndeterminateDatatype, so every approval decision returned HTTP 500 on a real
    deployment while the SQLite-backed tests passed. The indeterminate variant runs from
    `tool_broker.recover()` during application startup, so the same shape could refuse
    to boot the service.

    Asserting the domain outcome for a missing row is enough to discriminate: a
    driver-level type error is raised while planning, before any row is examined, so an
    untypeable statement can never reach `Conflict`/`NotFound`. Both the owner-supplied
    and owner-omitted branches are exercised, because the defect lived in the branch
    handling `owner=None`.
    """
    store = any_store

    for owner in (None, "lease_owner"):
        with pytest.raises(Conflict):
            store.finish_tool_continuation("toolinv_absent", owner=owner)
        with pytest.raises(NotFound):
            store.mark_tool_continuation_indeterminate("toolinv_absent", owner=owner)
