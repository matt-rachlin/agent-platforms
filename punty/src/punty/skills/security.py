from __future__ import annotations

import re
from typing import Any

from punty.errors import InvalidDefinition

_SENSITIVE_KEY = re.compile(
    r"(?:^|[_-])(password|passwd|secret|token|api[_-]?key|private[_-]?key|credentials?)(?:$|[_-])",
    re.IGNORECASE,
)


def reject_sensitive_keys(value: Any, *, label: str) -> None:
    """Reject secret-shaped data fields without ever including their values in errors."""

    pending: list[Any] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, nested in item.items():
                if _SENSITIVE_KEY.search(str(key)):
                    raise InvalidDefinition(
                        f"{label} contains forbidden secret-bearing field {key!r}; use a brokered connection reference"
                    )
                pending.append(nested)
        elif isinstance(item, list | tuple):
            pending.extend(item)


__all__ = ["reject_sensitive_keys"]
