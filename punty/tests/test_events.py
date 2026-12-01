import pytest

from punty.api.app import create_app
from punty.events.models import Actor, AggregateRef, EventAppend


def test_event_journal_hash_chain_detects_tampering(state) -> None:
    workspace = state.store.create_workspace("test", str(state.settings.workspace_root / "test"))
    run = state.store.create_run(workspace.id, "test run", "root-architect", "logical/general", 1.0)
    for kind in ("run.created", "run.started", "run.completed"):
        state.journal.append_sync(
            EventAppend(
                event_kind=kind,
                workspace_id=workspace.id,
                run_id=run.id,
                aggregate=AggregateRef(type="run", id=run.id),
                actor=Actor(type="system", id="test"),
                payload={"kind": kind},
                correlation_id="corr_test",
            )
        )
    assert state.journal.verify_chain(run.id) == (True, None)
    with state.store.transaction() as conn:
        conn.execute(
            "UPDATE events SET payload_json=? WHERE run_id=? AND sequence=2",
            ('{"tampered":true}', run.id),
        )
    valid, failed = state.journal.verify_chain(run.id)
    assert valid is False
    assert failed is not None


@pytest.mark.asyncio
async def test_workspace_event_feed_includes_run_and_runless_events(state) -> None:
    workspace = state.store.create_workspace(
        "workspace feed",
        str(state.settings.workspace_root / "workspace-feed"),
    )
    run = state.store.create_run(
        workspace.id,
        "feed run",
        "root-architect",
        "logical/general",
        1.0,
    )
    runless = await state.journal.append(
        EventAppend(
            event_kind="skill.definition_created",
            workspace_id=workspace.id,
            aggregate=AggregateRef(type="skill_definition", id="skill_feed"),
            actor=Actor(type="system", id="test"),
            payload={"skill_id": "skill_feed"},
        )
    )
    scoped = await state.journal.append(
        EventAppend(
            event_kind="run.started",
            workspace_id=workspace.id,
            run_id=run.id,
            aggregate=AggregateRef(type="run", id=run.id),
            actor=Actor(type="system", id="test"),
            payload={},
        )
    )

    assert await state.hub.wait_workspace(workspace.id, 0, timeout=0.01)
    events = state.journal.list_workspace(workspace.id)
    assert [event.event_id for event in events] == [runless.event_id, scoped.event_id]
    assert [event.global_sequence for event in events] == sorted(
        event.global_sequence for event in events
    )
    assert state.journal.latest_workspace_sequence(workspace.id) == scoped.global_sequence


def test_workspace_event_stream_is_in_live_openapi() -> None:
    paths = create_app().openapi()["paths"]
    assert "/api/v1/workspaces/{workspace_id}/events" in paths
    assert "/api/v1/workspaces/{workspace_id}/events/snapshot" in paths
