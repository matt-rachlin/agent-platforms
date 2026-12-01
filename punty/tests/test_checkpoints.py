"""LangGraph checkpoint persistence and restart recovery."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, TypedDict

import pytest

from punty.store.base import CheckpointRecord, CheckpointWriteRecord, SqlStore


def test_checkpoint_repository_round_trip(any_store: SqlStore) -> None:
    store = any_store
    record = CheckpointRecord(
        thread_id="thread_1",
        checkpoint_ns="",
        checkpoint_id="chk_1",
        parent_checkpoint_id=None,
        run_id="run_1",
        workspace_id="ws_1",
        serializer="msgpack",
        checkpoint="Y2hlY2twb2ludA==",
        metadata={"source": "loop", "step": 1},
        created_at="2026-08-09T00:00:00Z",
    )
    store.put_checkpoint(record)
    assert store.get_checkpoint("thread_1") == record
    assert store.get_checkpoint("thread_1", "", "chk_1") == record
    assert store.get_checkpoint("thread_1", "", "missing") is None

    child = dataclasses.replace(
        record,
        checkpoint_id="chk_2",
        parent_checkpoint_id="chk_1",
        created_at="2026-08-09T00:00:01Z",
    )
    store.put_checkpoint(child)
    assert store.get_checkpoint("thread_1").checkpoint_id == "chk_2"
    assert [item.checkpoint_id for item in store.list_checkpoints("thread_1")] == ["chk_2", "chk_1"]

    # Upsert, not duplicate.
    store.put_checkpoint(dataclasses.replace(child, checkpoint="dXBkYXRlZA=="))
    assert len(store.list_checkpoints("thread_1")) == 2
    assert store.get_checkpoint("thread_1", "", "chk_2").checkpoint == "dXBkYXRlZA=="

    write = CheckpointWriteRecord(
        thread_id="thread_1",
        checkpoint_ns="",
        checkpoint_id="chk_2",
        task_id="task_a",
        task_path="",
        idx=0,
        channel="messages",
        serializer="msgpack",
        value="dmFsdWU=",
    )
    store.put_checkpoint_writes([write])
    store.put_checkpoint_writes([write])
    assert store.list_checkpoint_writes("thread_1", "", "chk_2") == [write]

    store.delete_checkpoint_thread("thread_1")
    assert store.get_checkpoint("thread_1") is None
    assert store.list_checkpoint_writes("thread_1", "", "chk_2") == []


# LangGraph integration --------------------------------------------------------------
langgraph = pytest.importorskip(
    "langgraph", reason="install the 'agents' extra for LangGraph tests"
)


def _merge(left: list, right: list) -> list:
    return left + right


class GraphState(TypedDict, total=False):
    steps: Annotated[list, _merge]
    approved: bool


def _plan(state: dict) -> dict:
    return {"steps": ["planned"]}


def _execute(state: dict) -> dict:
    return {"steps": ["executed"], "approved": True}


def _build_graph(saver: Any) -> Any:
    from langgraph.graph import END, START, StateGraph

    State = GraphState
    plan, execute = _plan, _execute

    builder = StateGraph(State)
    builder.add_node("plan", plan)
    builder.add_node("execute", execute)
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "execute")
    builder.add_edge("execute", END)
    return builder.compile(checkpointer=saver, interrupt_before=["execute"])


def _saver(store: SqlStore) -> Any:
    from punty.store.checkpoints import PuntyCheckpointSaver

    return PuntyCheckpointSaver(store)


def test_graph_interrupt_and_resume_within_one_process(any_store: SqlStore) -> None:
    store = any_store
    graph = _build_graph(_saver(store))
    config = {"configurable": {"thread_id": "thread_resume"}}

    interrupted = graph.invoke({"steps": []}, config)
    assert interrupted["steps"] == ["planned"]
    assert graph.get_state(config).next == ("execute",)

    resumed = graph.invoke(None, config)
    assert resumed["steps"] == ["planned", "executed"]
    assert resumed["approved"] is True
    assert graph.get_state(config).next == ()


def test_sqlite_checkpoint_survives_a_restart(tmp_path: Path) -> None:
    from punty.store.sqlite import LocalStore

    database = tmp_path / "checkpoints.db"
    first = LocalStore(database)
    graph = _build_graph(_saver(first))
    config = {"configurable": {"thread_id": "thread_restart"}}
    assert graph.invoke({"steps": []}, config)["steps"] == ["planned"]
    del graph, first

    # New store object, new saver, new compiled graph: the durable state is the only link.
    second = LocalStore(database)
    restarted = _build_graph(_saver(second))
    assert restarted.get_state(config).next == ("execute",)
    assert restarted.invoke(None, config)["steps"] == ["planned", "executed"]


def test_postgres_checkpoint_survives_a_restart(pg_database: Callable[[], str]) -> None:
    from punty.store.postgres import PostgresStore

    dsn = pg_database()
    first = PostgresStore(dsn)
    graph = _build_graph(_saver(first))
    config = {"configurable": {"thread_id": "thread_restart_pg"}}
    assert graph.invoke({"steps": []}, config)["steps"] == ["planned"]
    checkpoints_before = len(first.list_checkpoints("thread_restart_pg"))
    assert checkpoints_before >= 1
    first.close()

    second = PostgresStore(dsn, migrate=False)
    try:
        restarted = _build_graph(_saver(second))
        assert restarted.get_state(config).next == ("execute",)
        assert restarted.invoke(None, config)["steps"] == ["planned", "executed"]
        assert len(second.list_checkpoints("thread_restart_pg")) > checkpoints_before
    finally:
        second.close()


def test_checkpoint_history_lists_newest_first(any_store: SqlStore) -> None:
    store = any_store
    graph = _build_graph(_saver(store))
    config = {"configurable": {"thread_id": "thread_history"}}
    graph.invoke({"steps": []}, config)
    graph.invoke(None, config)

    history = list(graph.get_state_history(config))
    assert len(history) >= 2
    steps = [snapshot.values.get("steps", []) for snapshot in history]
    assert ["planned", "executed"] in steps
