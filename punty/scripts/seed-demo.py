#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio

from punty.api.app import build_state


async def run(reset: bool) -> None:
    state = build_state()
    if reset:
        state.store.reset()
    result = await state.control.seed_demo()
    run_id = result["run"].id
    # Keep the loop alive long enough for the deterministic conversational turn
    # to finish; otherwise asyncio would cancel the background task.
    for _ in range(200):
        events = state.journal.list(run_id)
        if any(event.event_kind == "turn.completed" for event in events):
            break
        await asyncio.sleep(0.025)
    print(f"workspace={result['workspace'].id}")
    print(f"run={run_id}")
    print(f"state={state.store.get_run(run_id).state.value}")
    print(f"events={state.journal.latest_sequence(run_id)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.reset))
