from pathlib import Path

import asyncpg

from claw.db.agents import get_agent, list_agents

from .base import AgentDefinition
from .loader import load_agent_definition


class AgentRegistry:
    def __init__(
        self, pool: asyncpg.Pool, agents_dir: Path, workspaces_dir: Path = Path("workspaces")
    ):
        self._pool = pool
        self._agents_dir = agents_dir
        self._workspaces_dir = workspaces_dir
        self._cache: dict[str, AgentDefinition] = {}

    async def load_all(self) -> None:
        self._cache.clear()
        rows = await list_agents(self._pool)
        for row in rows:
            defn = load_agent_definition(
                self._agents_dir,
                row["id"],
                workspaces_dir=self._workspaces_dir,
                name=row["name"],
                model=row["model"],
                parent_id=row.get("parent_id"),
                metadata=row.get("metadata", {}),
            )
            self._cache[defn.id] = defn

    async def get(self, agent_id: str) -> AgentDefinition | None:
        if agent_id in self._cache:
            return self._cache[agent_id]
        row = await get_agent(self._pool, agent_id)
        if not row:
            return None
        defn = load_agent_definition(
            self._agents_dir,
            row["id"],
            workspaces_dir=self._workspaces_dir,
            name=row["name"],
            model=row["model"],
            parent_id=row.get("parent_id"),
            metadata=row.get("metadata", {}),
        )
        self._cache[defn.id] = defn
        return defn

    def list_ids(self) -> list[str]:
        return [k for k in self._cache if k != "router"]
