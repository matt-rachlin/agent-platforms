"""Parsing for explicit operator fan-out commands.

This intentionally recognizes a small, unambiguous command shape. A normal chat model
must never pretend it spawned agents when no runtime instances were created.
"""

import re


def parse_literal_fanout(content: str) -> list[str] | None:
    match = re.search(r"\bfan\s*out\s+(\d+)\s+agents?\b", content, re.IGNORECASE)
    if match is None:
        return None
    count = int(match.group(1))
    if count < 1 or count > 8:
        return None
    outputs = re.findall(
        r"(?:respond\w*|repl(?:y|ies))\s+with\s+(['\"])(.*?)\1", content, re.IGNORECASE
    )
    values = [value for _, value in outputs]
    return values if len(values) == count else None
