import logging

from fastapi import APIRouter, Depends, HTTPException

from claw.agent.registry import AgentRegistry
from claw.config import settings
from claw.server.deps import get_registry

logger = logging.getLogger("claw.routes.agents")
router = APIRouter()


@router.get("/agents")
async def list_agents(registry: AgentRegistry = Depends(get_registry)):
    return [
        {"id": defn.id, "name": defn.name, "model": defn.model}
        for defn in registry._cache.values()
        if defn.id != "router"
    ]


@router.post("/agents/{agent_id}/prompt")
async def update_agent_prompt(
    agent_id: str,
    body: dict,
    registry: AgentRegistry = Depends(get_registry),
):
    system_prompt = body.get("system_prompt")
    if system_prompt is None:
        raise HTTPException(status_code=400, detail="system_prompt is required")

    agents_dir = settings.agents_dir
    prompt_file = agents_dir / f"{agent_id.upper()}.md"

    try:
        prompt_file.write_text(system_prompt)
    except OSError as e:
        logger.error("Failed to write prompt file %s: %s", prompt_file, e)
        raise HTTPException(status_code=500, detail=f"Failed to write prompt: {e}")

    await registry.load_all()
    return {"ok": True}
