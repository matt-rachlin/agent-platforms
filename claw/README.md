---
doc_id: claw-readme
title: Claw
zone: code
kind: readme
status: active
owner: m
created: '2026-03-24'
last_updated: '2026-03-26'
last_verified: '2026-07-09'
tags:
- code
- readme
- experimental
- claw
---
# Claw

Local-first multi-agent AI system. Orchestrates intelligent workflows with full control over execution, memory, and system behavior. Separates agent orchestration and control (local) from model inference (Ollama API).

## Architecture

```
┌─ Interfaces ──────────────────────────────────────────────┐
│  CLI (typer)  │  Desktop (Electron)  │  Telegram  │  API  │
└───────┬───────┴──────────┬───────────┴─────┬──────┴───┬───┘
        └──────────────────┼─────────────────┘          │
                           ▼                            │
                    RouterAgent                         │
                    resolves agent → AgentRunner         │
                           │                            │
              ┌────────────┼────────────┐               │
              ▼            ▼            ▼               │
         ToolRegistry  OllamaClient  Observer           │
         shell,file,   async httpx   activity            │
         browser,      streaming     events              │
         delegate      + vision                          │
              │            │            │               │
              ▼            ▼            ▼               │
         PostgreSQL     Ollama      Redis               │
         (m/claw)     (:11434)    pub/sub              │
└───────────────────────────────────────────────────────┘
```

### Components

**Server** (`src/claw/server/`) — FastAPI on port 8100. CORS enabled.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/health` | Service health (DB, Redis, Ollama) |
| `POST` | `/chat/chat` | Async chat — returns conversation ID + SSE stream URL |
| `POST` | `/chat/chat/sync` | Sync chat — blocks until response |
| `GET` | `/chat/chat/{id}/stream` | SSE stream of response chunks |
| `GET` | `/chat/chat/{id}/messages` | Conversation message history |
| `GET` | `/agents` | List registered agents |
| `GET` | `/activity` | Active + recent agent runs |
| `GET` | `/activity/stream` | Real-time SSE event stream |
| `GET` | `/conversations?agent_id=` | List conversations + folders |
| `PATCH` | `/conversations/{id}` | Update title, icon, folder, position |
| `DELETE` | `/conversations/{id}` | Delete conversation |
| `POST/PATCH/DELETE` | `/conversations/folders/...` | Folder CRUD |
| `GET` | `/conversations/{id}/context` | Context usage (tokens, limit, %) |
| `POST` | `/conversations/{id}/compact` | Trigger conversation compaction |
| `GET/POST/PATCH/DELETE` | `/cron/...` | Cron job CRUD |

**Agent Framework** (`src/claw/agent/`) — Agents defined by:
1. **Database** (`claw.agents` table) — model, enabled, allowed_tools in metadata
2. **Markdown** (`agents/{ID}.md`) — agent definition (e.g., `ADA.md`, `ZUR.md`)
3. **Shared context** (`agents/_SYSTEM.md`) — prepended to all agents
4. **Identity** (`workspaces/{id}/ME.md`) — agent self-knowledge, appended to prompt

**Tool Framework** (`src/claw/tools/`) — Per-agent registries sandboxed to agent workspaces.

| Tool | Description |
|------|-------------|
| `shell` | Execute shell commands (cwd = agent workspace) |
| `read_file` | Read file (sandboxed to workspace) |
| `write_file` | Write file (sandboxed to workspace) |
| `list_dir` | List directory (sandboxed to workspace) |
| `delegate` | Spawn another agent (max depth 3) |
| `browser` | Playwright: navigate, screenshot, click, fill, evaluate |

**Compaction** (`src/claw/compact.py`) — Token estimation (len/4 heuristic), model context limits from Ollama, auto-compact at 80% usage. Summarizes old messages via LLM, keeps last 10 verbatim.

**Observability** (`src/claw/observe.py`) — 8 event types: agent.started/completed, llm.requested/responded, tool.called/result, delegate.started/completed.

**Cron Scheduler** (`src/claw/scheduler.py`) — Background task checks every 30s. Managed via `claw cron` TUI or `/cron` API.

## Agents

| Agent | Model | Role |
|-------|-------|------|
| **Ada** | kimi-k2.5:cloud | General-purpose assistant. Full tools + vision. Markdown/emoji/mermaid style. |
| **Zur** | glm-5:cloud | System admin expert. Read-only shell, structured wiki knowledge base. Proposes changes, never executes. |

## Desktop App (`desktop/`)

Electron + React + TypeScript + Tailwind CSS.

```bash
cd desktop
pnpm install
just dev            # browser at localhost:1420
just dev-electron   # Electron native window
```

Features:
- Streaming chat with full markdown + syntax highlighting + mermaid diagrams
- Conversation history with drag-and-drop folders in left sidebar
- Emoji picker with search + favorites (Ctrl+click to fav)
- Image attachments with inline preview + vision (model sees the image)
- Collapsible agent sidebar (right)
- Toggleable terminal panel (Ctrl+`) for real-time activity events
- Context usage bar per conversation + compact button
- Custom zoom (Ctrl+/- scales text, not layout)
- Chat input with up/down arrow history

## Setup

### Prerequisites

- Python 3.13+, [uv](https://docs.astral.sh/uv/)
- PostgreSQL 17+ (database `m`)
- Redis/Valkey 8+ (localhost:6379)
- [Ollama](https://ollama.com/) (localhost:11434)
- Node.js + pnpm (for desktop app)

### Install

```bash
just setup          # Python deps
just db-setup       # Create claw schema + seed agents
direnv allow        # Load env vars

# Desktop app
cd desktop && pnpm install
```

## Usage

```bash
# Server
just start          # background
just dev            # foreground with auto-reload

# CLI
uv run claw chat                    # interactive chat
uv run claw chat --agent zur        # talk to Zur
uv run claw health                  # check service health
uv run claw agents                  # list agents
uv run claw cron                    # manage cron jobs

# Desktop
cd desktop && just dev-electron     # Electron app

# API
curl -s localhost:8100/chat/chat/sync \
  -H 'Content-Type: application/json' \
  -d '{"message": "hello", "agent_id": "ada"}' | jq
```

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `CLAW_DATABASE_URL` | `postgresql:///m?host=/var/run/postgresql` | PostgreSQL |
| `CLAW_REDIS_URL` | `redis://localhost:6379/0` | Redis |
| `CLAW_OLLAMA_URL` | `http://localhost:11434` | Ollama |
| `CLAW_DEFAULT_MODEL` | `qwen3-coder:30b` | Default model |
| `CLAW_TELEGRAM_TOKEN` | _(empty)_ | Telegram bot token |
| `CLAW_AGENTS_DIR` | `agents` | Agent definitions |
| `CLAW_WORKSPACES_DIR` | `workspaces` | Agent workspaces |

## Adding Agents

1. Create `agents/{ID}.md` with the agent's full prompt
2. Insert into database:
```sql
INSERT INTO claw.agents (id, name, model, metadata)
VALUES ('coder', 'Coder', 'qwen3-coder:30b',
        '{"allowed_tools": ["shell", "read_file", "write_file", "list_dir", "delegate", "browser"]}');
```
3. Restart the server. A default `ME.md` is created in `workspaces/{id}/` automatically.

## Project Structure

```
claw/
├── agents/                 # Agent definitions (flat: ADA.md, ZUR.md, _SYSTEM.md)
├── workspaces/             # Per-agent sandboxes (gitignored)
│   ├── ada/               #   Ada's workspace + ME.md
│   └── zur/               #   Zur's workspace + wiki knowledge base
├── desktop/               # Electron + React desktop app
│   ├── electron/          #   Electron main process
│   ├── src/               #   React frontend
│   └── package.json
├── sql/                    # Database DDL
├── src/claw/
│   ├── config.py          # Settings (pydantic-settings)
│   ├── compact.py         # Conversation compaction
│   ├── observe.py         # Agent observability
│   ├── scheduler.py       # Cron scheduler
│   ├── server/            # FastAPI app + routes
│   ├── agent/             # Agent framework (runner, router, loader, registry)
│   ├── llm/               # Ollama client + types
│   ├── messaging/         # Redis pub/sub
│   ├── db/                # PostgreSQL layer
│   ├── tools/             # Tool framework (shell, filesystem, browser, agent, registry)
│   ├── client/            # CLI (chat, cron TUI)
│   └── telegram/          # Telegram bot
├── tests/
├── docs/                   # Architecture diagram
├── data/                   # Server logs/PID (gitignored)
├── justfile
├── pyproject.toml
└── .envrc
```

## Licence

MIT. See [LICENSE](LICENSE).
