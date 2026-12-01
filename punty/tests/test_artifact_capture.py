import pytest

from punty.runtime.artifacts import capture_response_artifacts


@pytest.mark.asyncio
async def test_fenced_html_is_promoted_to_a_real_artifact(state) -> None:
    from punty.domain import RunCreate, WorkspaceCreate

    workspace = await state.control.create_workspace(WorkspaceCreate(name="artifact-capture"))
    run = await state.control.create_run(workspace.id, RunCreate(title="Artifact capture"))
    ids = await capture_response_artifacts(
        content="Here it is:\n```html\n<!doctype html><h1>Capabilities</h1>\n```",
        workspace_id=workspace.id,
        run_id=run.id,
        turn_id="turn_12345678",
        agent_instance_id="agentinst_test",
        correlation_id="corr_test",
        artifacts=state.artifacts,
        journal=state.journal,
    )
    assert len(ids) == 1
    artifact = state.store.get_artifact(ids[0])
    assert artifact.media_type == "text/html"
    assert state.artifacts.read_bytes(artifact).startswith(b"<!doctype html>")
    assert any(event.event_kind == "artifact.created" for event in state.journal.list(run.id))
