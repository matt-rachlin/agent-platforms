#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
export PYTHONPATH="$ROOT/src"
export PUNTY_DATA_DIR="$TMP/data"
export PUNTY_WORKSPACE_ROOT="$TMP/workspaces"
export PUNTY_ARTIFACT_ROOT="$TMP/artifacts"
export PUNTY_DB_URL="sqlite:///$TMP/data/harness.db"
export PUNTY_DEMO_SEED=false
export PUNTY_MODE=demo
export PUNTY_RUNTIME=demo
export PUNTY_FAKE_MODEL_ENABLED=true
export PUNTY_LOCAL_EXECUTOR_ENABLED=true
SMOKE_PYTHON="${PYTHON:-$ROOT/.venv/bin/python}"
if [[ ! -x "$SMOKE_PYTHON" ]]; then
  SMOKE_PYTHON="python3"
fi
"$SMOKE_PYTHON" - <<'PY'
import asyncio
from punty.api.app import build_state

async def main():
    state=build_state()
    seed=await state.control.seed_demo()
    run_id=seed['run'].id
    for _ in range(100):
        events=state.journal.list(run_id)
        if any(event.event_kind=='turn.completed' for event in events): break
        await asyncio.sleep(.03)
    assert any(
        event.event_kind=='turn.completed' and event.payload['status']=='executed'
        for event in events
    ), 'demo did not complete its conversational execute turn'
    assert state.store.list_tasks(run_id)==[]
    assert state.store.list_approvals(run_id=run_id)==[]
    assert state.journal.verify_chain(run_id)==(True,None)
    print({'run_id':run_id,'events':state.journal.latest_sequence(run_id),'status':'executed'})
asyncio.run(main())
PY
