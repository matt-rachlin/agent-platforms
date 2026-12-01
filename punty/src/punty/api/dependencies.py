from __future__ import annotations

from fastapi import Request

from punty.app_state import AppState


def state(request: Request) -> AppState:
    harness: AppState = request.app.state.harness
    return harness
