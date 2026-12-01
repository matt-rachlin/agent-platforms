---
doc_id: claw-claude
title: claw
zone: code
kind: claude
status: active
owner: m
created: '2026-03-24'
last_updated: '2026-06-17'
last_verified: '2026-06-17'
tags: [code, claude, experimental, claw]
depends_on:
- kind: doc
  target: claw-readme
---
# claw

Local-first multi-agent AI system. FastAPI server on `:8100`, host PostgreSQL (`m` db, `claw` schema), host Redis, Ollama. Electron desktop client in `desktop/`.

## Quick start

```bash
just setup           # uv sync
just dev             # server foreground, auto-reload :8100
just start / stop    # background server (logs: data/claw.log)
just db-setup        # apply claw schema + seed
just db-reset        # drop + recreate schema (destructive)
just test            # all tests (hit real Postgres + Ollama)
```

## Request flow

Interface (CLI/API/Telegram/Desktop) → `RouterAgent` → `AgentRunner` tool-loop (max 10 iters) → streaming LLM → persist. Auto-compaction at 80% context.

## Agent definitions — two sources

- DB (`claw.agents`): runtime config — model, enabled, `allowed_tools` in metadata jsonb.
- Markdown (`agents/{ID}.md`): system prompt fragments. `agents/_SYSTEM.md` is prepended to all; loader also reads `workspaces/{id}/ME.md`. Final prompt is shared + agent + ME concatenated.

Live agents: **Ada** (`kimi-k2.5:cloud`, all tools + vision), **Zur** (`glm-5:cloud`, read-only shell, sysadmin advisor).

## Delegation & sandbox

- `delegate` tool (`tools/agent.py`) spawns child agents; max depth 3. Child `ToolRegistry` per level.
- Each agent has a sandboxed workspace at `workspaces/{agent_id}/` — fs tools + shell cwd are pinned there.

## Database

All tables in `claw` schema of `m`. asyncpg pool sets `search_path = claw, public` (both `server_settings` and per-conn init); init also configures jsonb codecs. SQL uses unqualified table names.

## Streaming

`POST /chat/chat` runs a bg task that publishes chunks to Redis pub/sub (`claw:conv:{id}`); SSE endpoint subscribes. `/chat/chat/sync` consumes the stream inline. Runner yields `tool_call` / `status` chunks for live progress.

## Observability

`Observer` (`observe.py`) keeps active + last-50 completed in memory, emits structured events via logging + Redis pub/sub (`claw:activity`). `GET /activity` snapshot, `GET /activity/stream` SSE.

## Cron scheduler

`scheduler.py` polls `cron_jobs` every 30s, parses with `croniter`. Managed via `claw cron` TUI or `/cron` API.

## Conventions

- Config: pydantic-settings, `CLAW_` env prefix. `.envrc` (direnv).
- FastAPI deps in `server/deps.py` pull from `request.app.state`.
- Telegram continuity: `chat_id` → conversation via `find_conversation_by_external(source="telegram", external_id=chat_id)`.
- Vision: desktop sends base64 in `images[]`; runner strips data-URL prefix and attaches to last user message.
- Desktop stack: Electron + React 19 + Vite + Tailwind v4 + pnpm + biome.

## Gotchas

- `ruff` rule `B008` ignored — FastAPI `Depends()` pattern.
- Tests hit the real `m` DB and real Ollama; isolation is cleanup-only.
- Per-agent tools are rebuilt in `RouterAgent._build_agent_tools()` and `AgentTool._build_child_registry()`.
