import uuid

import asyncpg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from claw.compact import compact_conversation, get_context_usage
from claw.db.agents import get_agent
from claw.db.conversations import (
    create_folder,
    delete_conversation,
    delete_folder,
    list_conversations,
    list_folders,
    move_conversation,
    rename_conversation,
    update_folder,
)
from claw.llm.client import OllamaClient
from claw.server.deps import get_llm, get_pool

router = APIRouter()


@router.get("/conversations")
async def get_conversations(
    agent_id: str,
    pool: asyncpg.Pool = Depends(get_pool),
):
    convs = await list_conversations(pool, agent_id)
    folders = await list_folders(pool, agent_id)
    return {
        "conversations": [
            {
                "id": str(c["id"]),
                "agent_id": c["agent_id"],
                "title": c["title"],
                "icon": c.get("icon", "💬"),
                "folder_id": str(c["folder_id"]) if c["folder_id"] else None,
                "position": c["position"],
                "updated_at": c["updated_at"].isoformat() if c["updated_at"] else None,
            }
            for c in convs
        ],
        "folders": [
            {
                "id": str(f["id"]),
                "name": f["name"],
                "agent_id": f["agent_id"],
                "parent_id": str(f["parent_id"]) if f["parent_id"] else None,
                "position": f["position"],
            }
            for f in folders
        ],
    }


class ConversationUpdate(BaseModel):
    title: str | None = None
    icon: str | None = None
    folder_id: str | None = None
    position: int | None = None


@router.patch("/conversations/{conversation_id}")
async def patch_conversation(
    conversation_id: uuid.UUID,
    body: ConversationUpdate,
    pool: asyncpg.Pool = Depends(get_pool),
):
    if body.title is not None:
        await rename_conversation(pool, conversation_id, body.title)
    if body.icon is not None:
        await pool.execute(
            "UPDATE conversations SET icon = $1 WHERE id = $2", body.icon, conversation_id
        )
    if body.folder_id is not None or body.position is not None:
        fid = uuid.UUID(body.folder_id) if body.folder_id else None
        await move_conversation(pool, conversation_id, fid, body.position or 0)
    return {"ok": True}


class FolderCreate(BaseModel):
    agent_id: str
    name: str
    parent_id: str | None = None


@router.post("/conversations/folders")
async def create_conv_folder(
    body: FolderCreate,
    pool: asyncpg.Pool = Depends(get_pool),
):
    pid = uuid.UUID(body.parent_id) if body.parent_id else None
    folder_id = await create_folder(pool, body.agent_id, body.name, pid)
    return {"id": str(folder_id)}


class FolderUpdate(BaseModel):
    name: str | None = None
    parent_id: str | None = None
    position: int | None = None


@router.patch("/conversations/folders/{folder_id}")
async def patch_folder(
    folder_id: uuid.UUID,
    body: FolderUpdate,
    pool: asyncpg.Pool = Depends(get_pool),
):
    pid = uuid.UUID(body.parent_id) if body.parent_id else ...
    if body.parent_id is None:
        pid = ...
    elif body.parent_id == "":
        pid = None
    else:
        pid = uuid.UUID(body.parent_id)

    updated = await update_folder(
        pool, folder_id, name=body.name, parent_id=pid, position=body.position
    )
    if not updated and body.name is None and body.position is None:
        raise HTTPException(status_code=404)
    return {"ok": True}


@router.delete("/conversations/folders/{folder_id}")
async def delete_conv_folder(
    folder_id: uuid.UUID,
    pool: asyncpg.Pool = Depends(get_pool),
):
    deleted = await delete_folder(pool, folder_id)
    if not deleted:
        raise HTTPException(status_code=404)
    return {"ok": True}


@router.delete("/conversations/{conversation_id}")
async def delete_conv(
    conversation_id: uuid.UUID,
    pool: asyncpg.Pool = Depends(get_pool),
):
    deleted = await delete_conversation(pool, conversation_id)
    if not deleted:
        raise HTTPException(status_code=404)
    return {"ok": True}


@router.get("/conversations/{conversation_id}/context")
async def get_conv_context(
    conversation_id: uuid.UUID,
    pool: asyncpg.Pool = Depends(get_pool),
    llm: OllamaClient = Depends(get_llm),
):
    from claw.db.conversations import get_conversation

    conv = await get_conversation(pool, conversation_id)
    if not conv:
        raise HTTPException(status_code=404)

    agent = await get_agent(pool, conv["agent_id"])
    model = agent["model"] if agent else "unknown"

    return await get_context_usage(pool, conversation_id, "", model, llm)


@router.post("/conversations/{conversation_id}/compact")
async def compact_conv(
    conversation_id: uuid.UUID,
    pool: asyncpg.Pool = Depends(get_pool),
    llm: OllamaClient = Depends(get_llm),
):
    from claw.db.conversations import get_conversation

    conv = await get_conversation(pool, conversation_id)
    if not conv:
        raise HTTPException(status_code=404)

    agent = await get_agent(pool, conv["agent_id"])
    model = agent["model"] if agent else "unknown"

    result = await compact_conversation(pool, conversation_id, llm, model)
    return result
