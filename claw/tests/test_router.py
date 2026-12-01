from pathlib import Path

from claw.agent.loader import load_agent_definition


def test_load_agent_definition():
    agents_dir = Path("agents")
    workspaces_dir = Path("workspaces")
    defn = load_agent_definition(
        agents_dir, "ada", workspaces_dir=workspaces_dir, name="Ada", model="test-model"
    )

    assert defn.id == "ada"
    assert defn.name == "Ada"
    assert defn.model == "test-model"
    assert len(defn.system_prompt) > 0
    # Should include ME.md content from workspace
    assert "Ada" in defn.system_prompt
