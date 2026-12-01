from pathlib import Path

from .base import AgentDefinition


def load_agent_definition(
    agents_dir: Path,
    agent_id: str,
    *,
    workspaces_dir: Path = Path("workspaces"),
    name: str = "",
    model: str = "",
    parent_id: str | None = None,
    metadata: dict | None = None,
) -> AgentDefinition:
    metadata = metadata or {}
    parts: list[str] = []

    # Shared system context (_SYSTEM.md in agents dir)
    system_file = agents_dir / "_SYSTEM.md"
    if system_file.exists():
        content = system_file.read_text().strip()
        if content:
            parts.append(content)

    # Agent definition (agents/{AGENT_ID}.md, uppercase)
    agent_file = agents_dir / f"{agent_id.upper()}.md"
    if agent_file.exists():
        content = agent_file.read_text().strip()
        if content:
            parts.append(content)

    # Agent identity from workspace (workspaces/{agent_id}/ME.md)
    workspace = workspaces_dir / agent_id
    me_file = workspace / "ME.md"
    if me_file.exists():
        content = me_file.read_text().strip()
        if content:
            parts.append(content)

    # Ensure workspace exists with ME.md
    ensure_workspace(workspace, agent_id, name)

    system_prompt = "\n\n".join(parts)
    allowed_tools = metadata.get("allowed_tools", [])

    return AgentDefinition(
        id=agent_id,
        name=name or agent_id.title(),
        model=model,
        system_prompt=system_prompt,
        parent_id=parent_id,
        allowed_tools=allowed_tools,
        metadata=metadata,
    )


def ensure_workspace(workspace: Path, agent_id: str, name: str = "") -> None:
    """Create workspace directory and default ME.md if they don't exist."""
    workspace.mkdir(parents=True, exist_ok=True)
    me_file = workspace / "ME.md"
    if not me_file.exists():
        display_name = name or agent_id.title()
        me_file.write_text(
            f"# {display_name}\n\nAgent ID: {agent_id}\nWorkspace: {workspace.resolve()}\n"
        )
