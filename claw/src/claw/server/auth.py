"""API key authentication for Claw endpoints."""

import logging

from fastapi import HTTPException, Request

from claw.config import settings

logger = logging.getLogger(__name__)


async def verify_api_key(request: Request):
    """FastAPI dependency that checks X-API-Key header or api_key query param.

    If CLAW_API_KEY is empty, auth is disabled (local dev mode).
    """
    if not settings.api_key:
        return  # Auth disabled

    key = request.headers.get("X-API-Key") or request.query_params.get("api_key")
    if key != settings.api_key:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
