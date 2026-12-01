import pytest

from claw.db.conversations import add_message, create_conversation, get_messages
from claw.db.pool import create_pool


@pytest.fixture
async def pool():
    p = await create_pool("postgresql:///m?host=/var/run/postgresql")
    yield p
    await p.close()


@pytest.mark.asyncio
async def test_conversation_roundtrip(pool):
    conv_id = await create_conversation(pool, "ada", source="test")

    await add_message(pool, conv_id, "user", "Hello")
    await add_message(pool, conv_id, "assistant", "Hi there!", model="test-model")

    messages = await get_messages(pool, conv_id)
    assert len(messages) == 2
    assert messages[0]["role"] == "user"
    assert messages[0]["content"] == "Hello"
    assert messages[1]["role"] == "assistant"
    assert messages[1]["content"] == "Hi there!"
    assert messages[1]["model"] == "test-model"

    # Cleanup
    await pool.execute("DELETE FROM conversations WHERE id = $1", conv_id)
