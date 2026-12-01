from __future__ import annotations

import base64
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from punty.tools.models import ToolConnectionView, ToolManifest

_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


@dataclass(slots=True)
class ResolvedConnection:
    """Connection material scoped to one executor call.

    ``repr`` intentionally omits credentials and there is no serialization helper.
    """

    public: ToolConnectionView
    _secrets: Mapping[str, str] = field(repr=False)

    def secret(self, name: str) -> str:
        try:
            return self._secrets[name]
        except KeyError as error:
            raise RuntimeError(f"connection secret {name!r} is not configured") from error

    def secret_names(self) -> frozenset[str]:
        return frozenset(self._secrets)

    def redaction_tokens(self) -> frozenset[str]:
        """Raw and derived credential forms that must never cross executor output."""

        tokens: set[str] = set()
        for secret in self._secrets.values():
            if not secret:
                continue
            raw_bytes = secret.encode()
            tokens.update(
                {
                    secret,
                    base64.b64encode(raw_bytes).decode(),
                    base64.urlsafe_b64encode(raw_bytes).decode(),
                    f"Bearer {secret}",
                }
            )
        auth = self.public.config.get("auth")
        if isinstance(auth, dict) and auth.get("kind", auth.get("type")) == "basic":
            username = auth.get("username")
            secret_name = auth.get("secret")
            if isinstance(username, str) and isinstance(secret_name, str):
                combined = f"{username}:{self.secret(secret_name)}".encode()
                for basic_token in (
                    base64.b64encode(combined).decode(),
                    base64.urlsafe_b64encode(combined).decode(),
                ):
                    tokens.update({basic_token, f"Basic {basic_token}"})
        return frozenset(tokens)

    def headers(self) -> dict[str, str]:
        """Build only operator-declared authentication headers.

        Supported config is intentionally small: ``auth.type=bearer`` or
        ``auth.type=header`` with an explicit header name and secret reference.
        """
        auth = self.public.config.get("auth")
        if not isinstance(auth, dict):
            return {}
        kind = auth.get("kind", auth.get("type"))
        secret_name = auth.get("secret")
        if not isinstance(secret_name, str):
            return {}
        if kind == "bearer":
            return {"authorization": f"Bearer {self.secret(secret_name)}"}
        if kind in {"api_key", "header"} and isinstance(auth.get("header"), str):
            header = str(auth["header"])
            if not _HEADER_NAME.fullmatch(header):
                raise RuntimeError("connection authentication header name is invalid")
            return {header: self.secret(secret_name)}
        if kind == "basic" and isinstance(auth.get("username"), str):
            username = str(auth["username"])
            if any(character in username for character in ("\r", "\n", ":")):
                raise RuntimeError("connection basic-auth username is invalid")
            token = base64.b64encode(f"{username}:{self.secret(secret_name)}".encode()).decode()
            return {"authorization": f"Basic {token}"}
        return {}


@dataclass(frozen=True, slots=True)
class ConnectorContext:
    workspace_id: str
    run_id: str
    agent_instance_id: str
    tool_call_id: str
    connection: ResolvedConnection | None


class ConnectorHandler(Protocol):
    def __call__(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> Awaitable[Any]: ...


class ConnectorValidator(Protocol):
    """Optional side-effect-free validation/plan hook used by admin dry runs."""

    def validate(
        self,
        *,
        manifest: ToolManifest,
        arguments: dict[str, Any],
        context: ConnectorContext,
    ) -> Awaitable[dict[str, Any]]: ...


# This alias is convenient for provider modules that register ordinary async functions.
ConnectorFunction = Callable[..., Awaitable[Any]]
ConnectionHealthHandler = Callable[[ResolvedConnection], Awaitable[dict[str, Any]]]


__all__ = [
    "ConnectorContext",
    "ConnectorFunction",
    "ConnectorHandler",
    "ConnectorValidator",
    "ConnectionHealthHandler",
    "ResolvedConnection",
]
