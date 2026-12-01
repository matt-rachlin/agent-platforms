from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(slots=True)
class PuntyError(Exception):
    code: str
    title: str
    detail: str
    status_code: int = 400
    extra: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.detail}"


class NotFound(PuntyError):
    def __init__(self, resource: str, identifier: str) -> None:
        super().__init__(
            code="not_found",
            title=f"{resource} not found",
            detail=f"No {resource} exists with ID {identifier}.",
            status_code=404,
        )


class Conflict(PuntyError):
    def __init__(self, detail: str) -> None:
        super().__init__("conflict", "State conflict", detail, 409)


class PolicyDenied(PuntyError):
    def __init__(self, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__("policy_denied", "Policy denied the operation", detail, 403, extra)


class ContextBudgetExceeded(PuntyError):
    """The mandatory part of a prompt does not fit inside the model input budget.

    Raised only when neither dropping optional context nor truncating the operator
    message can bring the real prompt under ``max_input_tokens - reserved_output_tokens``.
    """

    def __init__(self, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="context_budget_exceeded",
            title="Context exceeds the model input budget",
            detail=detail,
            status_code=422,
            extra=extra,
        )


class InvalidDefinition(PuntyError):
    def __init__(self, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__("invalid_definition", "Definition is invalid", detail, 422, extra)
