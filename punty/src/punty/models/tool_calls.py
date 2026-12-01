"""Normalize provider function-call payloads at the adapter boundary."""

from __future__ import annotations

import json
from typing import Any, Literal

from punty.models.base import ModelToolCall

#: How an assistant tool call's ``arguments`` must be encoded on the wire.
#:
#: ``json_string`` is the OpenAI chat-completions convention (and what LangChain's
#: OpenAI-format message converters expect).  ``object`` is Ollama's native
#: ``/api/chat`` convention: it rejects a JSON string with
#: ``Value looks like object, but can't find closing '}' symbol``.
ToolCallArgumentEncoding = Literal["json_string", "object"]


def harness_tool_call(call: ModelToolCall) -> dict[str, Any]:
    """The harness-canonical assistant tool call carried on :class:`ChatMessage`.

    ``arguments`` is always a decoded object here.  Wire encoding is a per-provider
    concern and happens in the adapter, never in the runtime, because the two
    supported conventions are mutually unparseable.
    """
    return {
        "id": call.id,
        "type": "function",
        "function": {"name": call.name, "arguments": dict(call.arguments)},
    }


def encode_tool_calls(
    raw_calls: Any, *, arguments: ToolCallArgumentEncoding
) -> list[dict[str, Any]]:
    """Re-encode harness-canonical assistant tool calls for one provider's wire format.

    Input that is already in the requested encoding passes through unchanged, so an
    adapter can be handed a message built by another adapter without corrupting it.
    """
    if not isinstance(raw_calls, list):
        return []
    encoded: list[dict[str, Any]] = []
    for raw in raw_calls:
        if not isinstance(raw, dict):
            continue
        function = raw.get("function")
        if not isinstance(function, dict):
            encoded.append(dict(raw))
            continue
        value = function.get("arguments", {})
        if arguments == "json_string":
            wire: Any = value if isinstance(value, str) else json.dumps(value, default=str)
        else:
            wire = value
            if isinstance(value, str):
                try:
                    decoded = json.loads(value)
                except (TypeError, ValueError):
                    decoded = None
                wire = decoded if isinstance(decoded, dict) else {}
        encoded.append(
            {
                **{key: item for key, item in raw.items() if key != "function"},
                "function": {**function, "arguments": wire},
            }
        )
    return encoded


def normalize_tool_calls(raw_calls: Any) -> list[ModelToolCall]:
    """Return safe, provider-neutral calls from OpenAI, Ollama, or LangChain shapes."""
    if not isinstance(raw_calls, list):
        return []
    normalized: list[ModelToolCall] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            normalized.append(
                ModelToolCall(
                    id=f"tool_call_{index + 1}",
                    name="",
                    parse_error="tool call must be an object",
                )
            )
            continue
        function = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        name = function.get("name") if isinstance(function, dict) else None
        arguments_raw = None
        if isinstance(function, dict):
            arguments_raw = function.get("arguments", function.get("args", {}))
        arguments: dict[str, Any] = {}
        parse_error: str | None = None
        if isinstance(arguments_raw, str):
            try:
                decoded = json.loads(arguments_raw)
                if isinstance(decoded, dict):
                    arguments = decoded
                else:
                    parse_error = "tool arguments must decode to an object"
            except (TypeError, ValueError) as exc:
                parse_error = f"invalid JSON arguments: {type(exc).__name__}"
        elif isinstance(arguments_raw, dict):
            arguments = arguments_raw
        elif arguments_raw is not None:
            parse_error = "tool arguments must be an object"
        if not isinstance(name, str) or not name.strip():
            parse_error = parse_error or "tool name is required"
            name = ""
        call_id = raw.get("id") or raw.get("tool_call_id") or f"tool_call_{index + 1}"
        normalized.append(
            ModelToolCall(
                id=str(call_id),
                name=name,
                arguments=arguments,
                parse_error=parse_error,
            )
        )
    return normalized
