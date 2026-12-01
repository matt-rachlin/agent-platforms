import uuid

import asyncpg


async def create_conversation(
    pool: asyncpg.Pool,
    agent_id: str,
    *,
    source: str = "cli",
    external_id: str | None = None,
    title: str | None = None,
) -> uuid.UUID:
    return await pool.fetchval(
        """
        INSERT INTO conversations (agent_id, source, external_id, title)
        VALUES ($1, $2, $3, $4)
        RETURNING id
        """,
        agent_id,
        source,
        external_id,
        title,
    )


async def get_conversation(pool: asyncpg.Pool, conversation_id: uuid.UUID) -> dict | None:
    row = await pool.fetchrow("SELECT * FROM conversations WHERE id = $1", conversation_id)
    return dict(row) if row else None


async def find_conversation_by_external(
    pool: asyncpg.Pool, source: str, external_id: str
) -> dict | None:
    row = await pool.fetchrow(
        """
        SELECT * FROM conversations
        WHERE source = $1 AND external_id = $2
        ORDER BY updated_at DESC LIMIT 1
        """,
        source,
        external_id,
    )
    return dict(row) if row else None


async def add_message(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
    role: str,
    content: str,
    *,
    model: str | None = None,
    token_count: int | None = None,
    duration_ms: int | None = None,
    metadata: dict | None = None,
) -> uuid.UUID:
    return await pool.fetchval(
        """
        INSERT INTO messages
            (conversation_id, role, content, model, token_count, duration_ms, metadata)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        RETURNING id
        """,
        conversation_id,
        role,
        content,
        model,
        token_count,
        duration_ms,
        metadata or {},
    )


async def get_messages(
    pool: asyncpg.Pool, conversation_id: uuid.UUID, *, limit: int = 100
) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT * FROM messages
        WHERE conversation_id = $1
        ORDER BY created_at ASC
        LIMIT $2
        """,
        conversation_id,
        limit,
    )
    return [dict(r) for r in rows]


async def list_conversations(pool: asyncpg.Pool, agent_id: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT id, agent_id, title, icon, source, folder_id, position, created_at, updated_at
        FROM conversations
        WHERE agent_id = $1
        ORDER BY position, updated_at DESC
        """,
        agent_id,
    )
    return [dict(r) for r in rows]


async def rename_conversation(pool: asyncpg.Pool, conversation_id: uuid.UUID, title: str) -> bool:
    result = await pool.execute(
        "UPDATE conversations SET title = $1 WHERE id = $2", title, conversation_id
    )
    return result == "UPDATE 1"


async def move_conversation(
    pool: asyncpg.Pool,
    conversation_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    position: int = 0,
) -> bool:
    result = await pool.execute(
        "UPDATE conversations SET folder_id = $1, position = $2 WHERE id = $3",
        folder_id,
        position,
        conversation_id,
    )
    return result == "UPDATE 1"


async def list_folders(pool: asyncpg.Pool, agent_id: str) -> list[dict]:
    rows = await pool.fetch(
        """
        SELECT id, agent_id, name, parent_id, position, created_at
        FROM conversation_folders
        WHERE agent_id = $1
        ORDER BY position, created_at
        """,
        agent_id,
    )
    return [dict(r) for r in rows]


async def create_folder(
    pool: asyncpg.Pool,
    agent_id: str,
    name: str,
    parent_id: uuid.UUID | None = None,
) -> uuid.UUID:
    return await pool.fetchval(
        """
        INSERT INTO conversation_folders (agent_id, name, parent_id)
        VALUES ($1, $2, $3)
        RETURNING id
        """,
        agent_id,
        name,
        parent_id,
    )


async def update_folder(
    pool: asyncpg.Pool,
    folder_id: uuid.UUID,
    *,
    name: str | None = None,
    parent_id: uuid.UUID | None = ...,
    position: int | None = None,
) -> bool:
    sets: list[str] = []
    args: list = []
    idx = 1

    if name is not None:
        sets.append(f"name = ${idx}")
        args.append(name)
        idx += 1
    if parent_id is not ...:
        sets.append(f"parent_id = ${idx}")
        args.append(parent_id)
        idx += 1
    if position is not None:
        sets.append(f"position = ${idx}")
        args.append(position)
        idx += 1

    if not sets:
        return False

    args.append(folder_id)
    query = f"UPDATE conversation_folders SET {', '.join(sets)} WHERE id = ${idx}"
    result = await pool.execute(query, *args)
    return result == "UPDATE 1"


async def delete_folder(pool: asyncpg.Pool, folder_id: uuid.UUID) -> bool:
    # Move conversations out of folder first
    await pool.execute("UPDATE conversations SET folder_id = NULL WHERE folder_id = $1", folder_id)
    result = await pool.execute("DELETE FROM conversation_folders WHERE id = $1", folder_id)
    return result == "DELETE 1"


async def delete_conversation(pool: asyncpg.Pool, conversation_id: uuid.UUID) -> bool:
    result = await pool.execute("DELETE FROM conversations WHERE id = $1", conversation_id)
    return result == "DELETE 1"
