import httpx


class ClawClient:
    def __init__(self, base_url: str = "http://localhost:8100"):
        self._client = httpx.AsyncClient(base_url=base_url, timeout=300.0)

    async def health(self) -> dict:
        resp = await self._client.get("/health")
        resp.raise_for_status()
        return resp.json()

    async def list_agents(self) -> list[dict]:
        resp = await self._client.get("/agents")
        resp.raise_for_status()
        return resp.json()

    async def chat(
        self,
        message: str,
        *,
        agent_id: str | None = None,
        conversation_id: str | None = None,
    ) -> tuple[str, str, list[dict]]:
        """Send a message and return (agent_id, conversation_id, messages)."""
        body: dict = {"message": message, "source": "cli"}
        if agent_id:
            body["agent_id"] = agent_id
        if conversation_id:
            body["conversation_id"] = conversation_id

        resp = await self._client.post("/chat/chat/sync", json=body)
        resp.raise_for_status()
        data = resp.json()

        return data["agent_id"], data["conversation_id"], data["messages"]

    async def list_cron_jobs(self) -> list[dict]:
        resp = await self._client.get("/cron")
        resp.raise_for_status()
        return resp.json()

    async def create_cron_job(self, name: str, agent_id: str, prompt: str, schedule: str) -> dict:
        resp = await self._client.post(
            "/cron",
            json={"name": name, "agent_id": agent_id, "prompt": prompt, "schedule": schedule},
        )
        resp.raise_for_status()
        return resp.json()

    async def update_cron_job(self, job_id: str, **kwargs) -> dict:
        resp = await self._client.patch(f"/cron/{job_id}", json=kwargs)
        resp.raise_for_status()
        return resp.json()

    async def delete_cron_job(self, job_id: str) -> dict:
        resp = await self._client.delete(f"/cron/{job_id}")
        resp.raise_for_status()
        return resp.json()

    async def close(self):
        await self._client.aclose()
