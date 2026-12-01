"""Shared preflight for dynamic JSON Schemas interpreted by the control plane."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote


class LocalSchemaReferenceError(ValueError):
    """A local reference graph is unsafe or cannot be resolved deterministically."""


_ANNOTATION_KEYS = frozenset(
    {"$comment", "const", "default", "description", "enum", "examples", "title"}
)


def validate_local_reference_graph(
    schema: dict[str, Any],
    *,
    label: str,
    max_expanded_nodes: int,
    max_reference_depth: int = 64,
) -> None:
    """Reject cyclic or explosively expanding local JSON-Pointer references.

    Dynamic/recursive references are intentionally unsupported for project/model/
    operator-controlled schemas. Plain ``$ref`` remains available for acyclic local
    ``$defs`` reuse, but its expanded validation cost is bounded before jsonschema is
    allowed to compile or interpret the document.
    """

    def resolve(reference: str) -> Any:
        if not reference.startswith("#"):
            raise LocalSchemaReferenceError(f"{label} may use only local fragment references")
        fragment = unquote(reference[1:])
        if not fragment.startswith("/"):
            raise LocalSchemaReferenceError(
                f"{label} references must use local JSON Pointer fragments"
            )
        current: Any = schema
        for encoded_part in fragment[1:].split("/"):
            cursor = 0
            while cursor < len(encoded_part):
                if encoded_part[cursor] == "~" and (
                    cursor + 1 >= len(encoded_part) or encoded_part[cursor + 1] not in {"0", "1"}
                ):
                    raise LocalSchemaReferenceError(
                        f"{label} contains an invalid JSON Pointer escape"
                    )
                cursor += 2 if encoded_part[cursor] == "~" else 1
            part = encoded_part.replace("~1", "/").replace("~0", "~")
            if isinstance(current, dict) and part in current:
                current = current[part]
            elif isinstance(current, list) and part.isdigit():
                index = int(part)
                if index >= len(current):
                    raise LocalSchemaReferenceError(
                        f"{label} contains an unresolved local reference"
                    )
                current = current[index]
            else:
                raise LocalSchemaReferenceError(f"{label} contains an unresolved local reference")
        if not isinstance(current, dict | bool):
            raise LocalSchemaReferenceError(f"{label} local reference does not identify a schema")
        return current

    memo: dict[int, tuple[int, int]] = {}

    def expanded_cost(
        value: Any,
        active: frozenset[int],
    ) -> tuple[int, int]:
        if not isinstance(value, dict | list):
            return 1, 0
        identity = id(value)
        if identity in active:
            raise LocalSchemaReferenceError(f"{label} contains a local reference cycle")
        cached = memo.get(identity)
        if cached is not None:
            return cached
        next_active = active | {identity}
        cost = 1
        reference_span = 0
        children: Iterable[tuple[Any, Any]]
        if isinstance(value, list):
            children = enumerate(value)
        else:
            for dynamic_key in ("$dynamicRef", "$recursiveRef"):
                if dynamic_key in value:
                    raise LocalSchemaReferenceError(
                        f"{label} may not use dynamic or recursive references"
                    )
            reference = value.get("$ref")
            if reference is not None:
                if not isinstance(reference, str):
                    raise LocalSchemaReferenceError(f"{label} contains an invalid $ref")
                referenced_cost, referenced_span = expanded_cost(
                    resolve(reference),
                    next_active,
                )
                cost += referenced_cost
                reference_span = max(reference_span, referenced_span + 1)
            children = (
                (key, child)
                for key, child in value.items()
                if key not in _ANNOTATION_KEYS and key != "$ref"
            )
        for _key, child in children:
            child_cost, child_reference_span = expanded_cost(child, next_active)
            cost += child_cost
            reference_span = max(reference_span, child_reference_span)
            if cost > max_expanded_nodes:
                raise LocalSchemaReferenceError(
                    f"{label} exceeds the expanded-reference cost limit"
                )
        if reference_span > max_reference_depth:
            raise LocalSchemaReferenceError(f"{label} exceeds the local-reference depth limit")
        memo[identity] = cost, reference_span
        return cost, reference_span

    expanded_cost(schema, frozenset())


__all__ = ["LocalSchemaReferenceError", "validate_local_reference_graph"]
