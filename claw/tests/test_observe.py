import pytest

from claw.observe import AgentEvent, Observer


@pytest.mark.asyncio
async def test_start_and_end_run():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-123")

    activity = obs.get_activity()
    assert len(activity["active"]) == 1
    assert activity["active"][0]["agent_id"] == "ada"
    assert activity["active"][0]["conversation_id"] == "conv-123"
    assert len(activity["recent"]) == 0

    await obs.end_run(run_id)

    activity = obs.get_activity()
    assert len(activity["active"]) == 0
    assert len(activity["recent"]) == 1
    assert activity["recent"][0]["agent_id"] == "ada"
    assert activity["recent"][0]["duration_ms"] is not None


@pytest.mark.asyncio
async def test_emit_tracks_events():
    obs = Observer()
    run_id = obs.start_run("ada", "conv-456")

    event = AgentEvent("agent.started", "ada", "conv-456", {"message": "hello"})
    await obs.emit(event, run_id=run_id)

    activity = obs.get_activity()
    assert len(activity["active"][0]["events"]) == 1
    assert activity["active"][0]["events"][0]["event_type"] == "agent.started"


@pytest.mark.asyncio
async def test_emit_without_run_id():
    obs = Observer()
    event = AgentEvent("agent.started", "ada", "conv-789")
    # Should not raise even without a run_id
    await obs.emit(event)


@pytest.mark.asyncio
async def test_recent_capped_at_50():
    obs = Observer()
    for i in range(60):
        run_id = obs.start_run("ada", f"conv-{i}")
        await obs.end_run(run_id)

    activity = obs.get_activity()
    assert len(activity["recent"]) == 50


@pytest.mark.asyncio
async def test_end_run_unknown_id():
    obs = Observer()
    # Should not raise
    await obs.end_run("nonexistent")


def test_event_to_dict():
    event = AgentEvent("tool.called", "ada", "conv-123", {"tool": "shell"})
    d = event.to_dict()
    assert d["event_type"] == "tool.called"
    assert d["agent_id"] == "ada"
    assert d["data"]["tool"] == "shell"
    assert "timestamp" in d


@pytest.mark.asyncio
async def test_run_to_dict():
    obs = Observer()
    run_id = obs.start_run("zur", "conv-abc")
    await obs.end_run(run_id)

    run_dict = obs.get_activity()["recent"][0]
    assert run_dict["agent_id"] == "zur"
    assert run_dict["conversation_id"] == "conv-abc"
    assert "started_at" in run_dict
    assert "completed_at" in run_dict
    assert "duration_ms" in run_dict
