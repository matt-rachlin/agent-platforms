import uuid

import pytest

from claw.db.pool import create_pool
from claw.memory.embeddings import EmbeddingClient
from claw.memory.manager import MemoryManager

DB_URL = "postgresql:///m?host=/var/run/postgresql"
AGENT_ID = "ada"


@pytest.fixture
async def pool():
    p = await create_pool(DB_URL)
    yield p
    await p.close()


@pytest.fixture
async def embeddings():
    client = EmbeddingClient()
    yield client
    await client.close()


@pytest.fixture
async def manager(pool, embeddings):
    return MemoryManager(pool, embeddings)


@pytest.fixture(autouse=True)
async def cleanup(pool):
    """Remove test memories after each test."""
    yield
    await pool.execute(
        "DELETE FROM memories WHERE agent_id = $1 AND source = $2",
        AGENT_ID,
        "_test",
    )


@pytest.mark.asyncio
async def test_store_and_search(manager):
    memory_id = await manager.store(
        AGENT_ID,
        "The capital of France is Paris, known for the Eiffel Tower.",
        "semantic",
        source="_test",
        importance=0.8,
        tags=["geography", "facts"],
    )
    assert isinstance(memory_id, uuid.UUID)

    results = await manager.search(AGENT_ID, "capital of France")
    assert len(results) > 0
    found = any(r["id"] == memory_id for r in results)
    assert found, "Stored memory not found in search results"

    match = next(r for r in results if r["id"] == memory_id)
    assert match["content"] == "The capital of France is Paris, known for the Eiffel Tower."
    assert match["importance"] == pytest.approx(0.8, abs=0.01)
    assert "geography" in match["tags"]


@pytest.mark.asyncio
async def test_search_with_type_filter(manager):
    await manager.store(
        AGENT_ID,
        "Episodic event: visited the museum",
        "episodic",
        source="_test",
        importance=0.6,
    )
    await manager.store(
        AGENT_ID,
        "Semantic fact: museums preserve artifacts",
        "semantic",
        source="_test",
        importance=0.7,
    )

    episodic_results = await manager.search(AGENT_ID, "museum", type="episodic", limit=10)
    for r in episodic_results:
        assert r["type"] == "episodic"

    semantic_results = await manager.search(AGENT_ID, "museum", type="semantic", limit=10)
    for r in semantic_results:
        assert r["type"] == "semantic"


@pytest.mark.asyncio
async def test_recall_format(manager):
    await manager.store(
        AGENT_ID,
        "Python was created by Guido van Rossum in 1991.",
        "semantic",
        source="_test",
        importance=0.7,
    )

    text = await manager.recall(AGENT_ID, "Python programming language")
    assert isinstance(text, str)
    assert "[semantic]" in text
    assert "Python" in text


@pytest.mark.asyncio
async def test_recall_empty(manager):
    text = await manager.recall(AGENT_ID, "completely unique nonsensical query xyzzy42 foobar99")
    # May return empty or unrelated; just ensure it doesn't crash
    assert isinstance(text, str)


@pytest.mark.asyncio
async def test_forget(manager):
    memory_id = await manager.store(
        AGENT_ID,
        "This memory should be forgotten after test.",
        "semantic",
        source="_test",
        importance=0.5,
    )

    forgotten = await manager.forget(AGENT_ID, memory_id)
    assert forgotten is True

    results = await manager.search(AGENT_ID, "forgotten after test")
    found_ids = [r["id"] for r in results]
    assert memory_id not in found_ids, "Forgotten memory still appears in search"


@pytest.mark.asyncio
async def test_forget_nonexistent(manager):
    fake_id = uuid.uuid4()
    forgotten = await manager.forget(AGENT_ID, fake_id)
    assert forgotten is False


@pytest.mark.asyncio
async def test_decay(manager, pool):
    memory_id = await manager.store(
        AGENT_ID,
        "Old episodic memory for decay testing.",
        "episodic",
        source="_test",
        importance=0.8,
    )

    # Backdate accessed_at to trigger decay
    await pool.execute(
        "UPDATE memories SET accessed_at = now() - interval '30 days' WHERE id = $1",
        memory_id,
    )

    count = await manager.decay(AGENT_ID, decay_factor=0.5)
    assert count >= 1

    row = await pool.fetchrow("SELECT importance FROM memories WHERE id = $1", memory_id)
    assert row["importance"] == pytest.approx(0.4, abs=0.01)


@pytest.mark.asyncio
async def test_stats(manager):
    await manager.store(
        AGENT_ID,
        "Episodic stat test",
        "episodic",
        source="_test",
        importance=0.6,
    )
    await manager.store(
        AGENT_ID,
        "Semantic stat test",
        "semantic",
        source="_test",
        importance=0.8,
    )

    stats = await manager.stats(AGENT_ID)
    assert stats["episodic_count"] >= 1
    assert stats["semantic_count"] >= 1
    assert stats["avg_importance"] is not None
