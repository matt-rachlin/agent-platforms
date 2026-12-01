import json
import uuid

from claw.memory.manager import MemoryManager

from .base import Tool, ToolResult


class MemoryTool(Tool):
    def __init__(self, memory_manager: MemoryManager, agent_id: str | None = None):
        self._manager = memory_manager
        self._agent_id = agent_id

    @property
    def name(self) -> str:
        return "memory"

    @property
    def description(self) -> str:
        return (
            "Store, search, and manage the agent's long-term memory. Use the "
            "'remember' action to save important information, facts, user preferences, "
            "or context that should persist across conversations. Use 'recall' to search "
            "memories by a natural language query, returning the most relevant results "
            "ranked by semantic similarity, keyword match, importance, and recency. Use "
            "'forget' to expire a specific memory by its ID when it is no longer needed "
            "or is incorrect. Returns a ToolResult with the operation outcome."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["remember", "recall", "forget"],
                    "description": (
                        "The memory operation to perform. 'remember' stores new content, "
                        "'recall' searches existing memories, 'forget' expires a memory."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "For 'remember': the content to store. "
                        "For 'recall': the search query. "
                        "Not used for 'forget'."
                    ),
                },
                "memory_id": {
                    "type": "string",
                    "description": "UUID of the memory to forget. Required for 'forget' action.",
                },
                "type": {
                    "type": "string",
                    "enum": ["episodic", "semantic"],
                    "description": (
                        "Memory type. 'episodic' for events and experiences, "
                        "'semantic' for facts and knowledge. Defaults to 'semantic'."
                    ),
                    "default": "semantic",
                },
                "importance": {
                    "type": "number",
                    "description": "Importance score from 0.0 to 1.0. Defaults to 0.5.",
                    "default": 0.5,
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Tags for categorizing the memory.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results for 'recall'. Defaults to 5.",
                    "default": 5,
                },
            },
            "required": ["action"],
        }

    async def execute(self, params: dict) -> ToolResult:
        action = params.get("action")
        if not action:
            return ToolResult(success=False, output="", error="No action provided")

        # agent_id must be injected into params by the agent runtime before calling
        agent_id = params.get("agent_id", "")
        if not agent_id:
            return ToolResult(success=False, output="", error="agent_id is required in params")

        if action == "remember":
            return await self._remember(agent_id, params)
        elif action == "recall":
            return await self._recall(agent_id, params)
        elif action == "forget":
            return await self._forget(agent_id, params)
        else:
            return ToolResult(success=False, output="", error=f"Unknown action: {action}")

    async def _remember(self, agent_id: str, params: dict) -> ToolResult:
        content = params.get("content", "")
        if not content:
            return ToolResult(success=False, output="", error="content is required for 'remember'")

        mem_type = params.get("type", "semantic")
        importance = params.get("importance", 0.5)
        tags = params.get("tags", [])

        memory_id = await self._manager.store(
            agent_id,
            content,
            mem_type,
            importance=importance,
            tags=tags,
        )
        return ToolResult(
            success=True,
            output=f"Stored {mem_type} memory: {memory_id}",
        )

    async def _recall(self, agent_id: str, params: dict) -> ToolResult:
        query = params.get("content", "")
        if not query:
            return ToolResult(
                success=False, output="", error="content (query) is required for 'recall'"
            )

        limit = params.get("limit", 5)
        mem_type = params.get("type")

        results = await self._manager.search(agent_id, query, type=mem_type, limit=limit)
        if not results:
            return ToolResult(success=True, output="No memories found.")

        formatted = []
        for r in results:
            entry = {
                "id": str(r["id"]),
                "type": r["type"],
                "content": r["content"],
                "importance": r["importance"],
                "tags": r["tags"],
                "created_at": r["created_at"].isoformat(),
            }
            if r.get("summary"):
                entry["summary"] = r["summary"]
            formatted.append(entry)

        return ToolResult(success=True, output=json.dumps(formatted, indent=2))

    async def _forget(self, agent_id: str, params: dict) -> ToolResult:
        memory_id_str = params.get("memory_id", "")
        if not memory_id_str:
            return ToolResult(success=False, output="", error="memory_id is required for 'forget'")

        try:
            memory_id = uuid.UUID(memory_id_str)
        except ValueError:
            return ToolResult(success=False, output="", error=f"Invalid UUID: {memory_id_str}")

        forgotten = await self._manager.forget(agent_id, memory_id)
        if forgotten:
            return ToolResult(success=True, output=f"Memory {memory_id} expired.")
        return ToolResult(success=False, output="", error=f"Memory {memory_id} not found")
