import logging
import uuid

import asyncpg

from claw.db.conversations import get_messages
from claw.llm.client import OllamaClient
from claw.llm.types import ChatMessage, ChatRequest

logger = logging.getLogger(__name__)

AUTO_COMPACT_THRESHOLD = 0.8
KEEP_LAST_MESSAGES = 10

SUMMARY_PROMPT = (
    "Summarize the following conversation concisely. "
    "Preserve key facts, decisions, and context that would be needed "
    "to continue the conversation naturally. Be brief but complete."
)


def estimate_tokens(text: str) -> int:
    return len(text) // 4


def estimate_message_tokens(messages: list[dict]) -> int:
    return sum(estimate_tokens(m["content"]) for m in messages)


async def get_context_usage(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
    system_prompt: str,
    model: str,
    llm: OllamaClient,
) -> dict:
    messages = await get_messages(pool, conversation_id)
    prompt_tokens = estimate_tokens(system_prompt)
    message_tokens = estimate_message_tokens(messages)
    total_tokens = prompt_tokens + message_tokens
    context_limit = await llm.get_context_length(model)
    usage_percent = round(total_tokens / context_limit * 100, 1) if context_limit else 0

    return {
        "tokens_used": total_tokens,
        "context_limit": context_limit,
        "usage_percent": usage_percent,
        "message_count": len(messages),
    }


async def compact_conversation(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
    llm: OllamaClient,
    model: str,
    *,
    keep_last: int = KEEP_LAST_MESSAGES,
) -> dict:
    messages = await get_messages(pool, conversation_id)

    if len(messages) <= keep_last + 1:
        return {"compacted": False, "reason": "Not enough messages"}

    # Split: old messages to summarize, recent to keep
    old_messages = messages[:-keep_last]
    kept_messages = messages[-keep_last:]

    # Build summary request
    conversation_text = "\n".join(f"{m['role']}: {m['content']}" for m in old_messages)

    request = ChatRequest(
        model=model,
        messages=[
            ChatMessage(role="system", content=SUMMARY_PROMPT),
            ChatMessage(role="user", content=conversation_text),
        ],
        stream=False,
    )

    logger.info(
        "Compacting conversation %s: %d messages → summary + %d kept",
        conversation_id,
        len(messages),
        len(kept_messages),
    )

    response = await llm.chat(request)
    summary = response.message.content

    # Delete old messages from DB
    old_ids = [m["id"] for m in old_messages]
    await pool.execute(
        "DELETE FROM messages WHERE id = ANY($1::uuid[])",
        old_ids,
    )

    # Insert summary as first message
    first_kept = kept_messages[0]["created_at"]
    await pool.execute(
        """
        INSERT INTO messages (conversation_id, role, content, metadata, created_at)
        VALUES ($1, 'system', $2, $3, $4)
        """,
        conversation_id,
        f"[Conversation Summary]\n{summary}",
        {"is_summary": True, "original_count": len(old_messages)},
        first_kept,
    )

    new_messages = await get_messages(pool, conversation_id)
    return {
        "compacted": True,
        "removed": len(old_messages),
        "kept": len(kept_messages),
        "new_message_count": len(new_messages),
        "summary_tokens": estimate_tokens(summary),
    }


async def auto_compact_if_needed(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
    system_prompt: str,
    llm: OllamaClient,
    model: str,
) -> bool:
    """Check context usage and compact if over threshold. Returns True if compacted."""
    usage = await get_context_usage(pool, conversation_id, system_prompt, model, llm)
    if usage["usage_percent"] < AUTO_COMPACT_THRESHOLD * 100:
        return False

    logger.info(
        "Auto-compacting conversation %s (%.1f%% context used)",
        conversation_id,
        usage["usage_percent"],
    )
    await compact_conversation(pool, conversation_id, llm, model)
    return True
