# Start Here

This ZIP is an initialized Punty implementation workspace for Claude Code.

## 1. Extract and enter the repository

```bash
unzip punty-bootstrap.zip
cd punty
```

The archive includes Git history and Claude Code specialist definitions.

## 2. Probe and prepare the actual machine

```bash
./scripts/prepare-claude-workspace.sh
```

This creates `.env` if absent, collects a redacted system report at `local/system-info/latest.md`, validates the normative contracts, runs the backend tests, and exercises the end-to-end demo.

## 3. Start Claude Code

```bash
claude
```

Give Claude Code:

```text
Read prompts/CLAUDE_CODE_KICKOFF.md and carry it out.
```

The more focused target-host prompt is `local/CLAUDE_LOCAL_FINISH_PROMPT.md`.

## 4. Run the working product now

```bash
cp -n .env.example .env
PYTHONPATH=src python -m uvicorn punty.api.app:create_app --factory --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`.

The zero-dependency browser workbench is functional and served by the API. The Electron workbench under `apps/electron/` is the intended production UI; install it with `make workbench-install`.

## Proven here

- contract validation;
- 15 backend tests;
- dynamic agent/team vertical slice;
- approval interrupt and resume;
- model and tool gateway seams;
- native and local-development execution paths;
- hash-chained canonical events and verification;
- API, SSE, files, artifacts, memory, messaging, executions, and static workbench;
- complete smoke flow ending in a completed run.

## Target-host work remains

Production PostgreSQL/NATS/LanceDB wiring, hardened rootless Podman validation, live LangChain/LangGraph integration, provider credentials, local GPU inference, Electron workbench build/visual tests, PTY streaming, and user-systemd/Quadlet operations require the operator's real Fedora machine and are explicitly tasked in `TASKS.md`.
