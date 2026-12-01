#!/usr/bin/env python3
"""Print the configured local operator token on explicit operator request."""

from __future__ import annotations

import stat

from punty.api.auth import MIN_OPERATOR_TOKEN_LENGTH, OperatorAuth
from punty.config import get_settings


def main() -> int:
    settings = get_settings()
    if not settings.auth_required:
        print("Operator authentication is disabled (PUNTY_AUTH_REQUIRED=false).")
        return 0
    OperatorAuth.build(
        enabled=True,
        host=settings.host,
        public_base_url=settings.public_base_url,
        data_dir=settings.data_dir,
        configured_token=settings.operator_token,
        session_ttl_seconds=settings.session_ttl_seconds,
        cors_origins=settings.cors_origins,
    )
    if settings.operator_token is not None:
        token = settings.operator_token.strip()
    else:
        path = settings.data_dir / "operator-token"
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) & 0o077:
            raise RuntimeError(f"Refusing to display insecure operator token file: {path}")
        token = path.read_text(encoding="utf-8").strip()
    if len(token) < MIN_OPERATOR_TOKEN_LENGTH:
        raise RuntimeError("Operator token is missing or too short")
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
