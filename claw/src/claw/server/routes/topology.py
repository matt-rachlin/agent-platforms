"""Agent topology endpoint — live agent delegation graph."""
import logging

from fastapi import APIRouter, Depends

from claw.server.deps import get_observer, get_pool

logger = logging.getLogger("claw.routes.topology")
router = APIRouter(prefix="/topology", tags=["topology"])


@router.get("/active")
async def get_active_topology(observer=Depends(get_observer), pool=Depends(get_pool)):
    activity = observer.get_activity()
    nodes = []
    edges = []
    seen: set[str] = set()
    agent_tools: dict[str, set[str]] = {}
    agent_cost: dict[str, float] = {}

    # Fetch agent model names from DB
    agent_models: dict[str, str] = {}
    try:
        rows = await pool.fetch("SELECT id, model FROM agents")
        agent_models = {r["id"]: r["model"] for r in rows}
    except Exception:
        logger.debug("Failed to query agent models", exc_info=True)

    # Fetch per-agent cost from cost_ledger
    try:
        rows = await pool.fetch(
            "SELECT agent_id, SUM(cost_usd) AS total_cost FROM cost_ledger GROUP BY agent_id"
        )
        agent_cost = {r["agent_id"]: float(r["total_cost"]) for r in rows}
    except Exception:
        logger.debug("Failed to query agent costs", exc_info=True)

    for run in activity.get("active", []):
        aid = run.get("agent_id", "unknown")
        if aid not in seen:
            nodes.append({
                "id": aid,
                "name": aid.title(),
                "state": "active",
                "model": agent_models.get(aid),
                "cost": agent_cost.get(aid, 0),
            })
            seen.add(aid)

        for evt in run.get("events", []):
            etype = evt.get("event_type", "")
            if etype == "delegate.started":
                target = evt.get("data", {}).get("target")
                if target:
                    edges.append({
                        "source": aid,
                        "target": target,
                        "depth": evt.get("data", {}).get("depth", 1),
                        "active": True,
                    })
                    if target not in seen:
                        nodes.append({
                            "id": target,
                            "name": target.title(),
                            "state": "active",
                            "model": agent_models.get(target),
                            "cost": agent_cost.get(target, 0),
                        })
                        seen.add(target)

            # Collect tool calls per agent
            if etype in ("tool.called", "tool.started"):
                tool_name = evt.get("data", {}).get("tool") or evt.get("data", {}).get("name")
                if tool_name:
                    agent_tools.setdefault(aid, set()).add(tool_name)

    # Attach tool nodes
    tool_nodes = []
    tool_edges = []
    for aid, tools in agent_tools.items():
        for tool in sorted(tools):
            tool_id = f"tool:{aid}:{tool}"
            tool_nodes.append({"id": tool_id, "name": tool, "type": "tool"})
            tool_edges.append({"source": aid, "target": tool_id, "type": "uses_tool"})

    return {
        "nodes": nodes + tool_nodes,
        "edges": edges + tool_edges,
    }
