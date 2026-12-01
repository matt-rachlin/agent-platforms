import httpx


class EmbeddingClient:
    def __init__(
        self,
        base_url: str = "http://localhost:11434",
        model: str = "all-minilm",
    ):
        self.base_url = base_url
        self.model = model
        self._client = httpx.AsyncClient(timeout=30)

    async def embed(self, text: str) -> list[float]:
        """Generate embedding vector for text using Ollama."""
        resp = await self._client.post(
            f"{self.base_url}/api/embed",
            json={"model": self.model, "input": text},
        )
        resp.raise_for_status()
        return resp.json()["embeddings"][0]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Generate embeddings for multiple texts."""
        resp = await self._client.post(
            f"{self.base_url}/api/embed",
            json={"model": self.model, "input": texts},
        )
        resp.raise_for_status()
        return resp.json()["embeddings"]

    async def close(self):
        await self._client.aclose()
