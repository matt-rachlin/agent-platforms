"""Validation for host-rendered interactive artifact manifests."""

from __future__ import annotations

import json
from typing import Any

import jsonschema
from referencing import Registry

from punty.schema_security import validate_local_reference_graph

WIDGET_MEDIA_TYPE = "application/vnd.punty.widget+json"
_MAX_STATE_SCHEMA_BYTES = 131_072
_MAX_STATE_SCHEMA_DEPTH = 32
_MAX_STATE_SCHEMA_NODES = 4_096
_MAX_WIDGET_STATE_BYTES = 65_536
_LOCAL_SCHEMA_REGISTRY: Registry[Any] = Registry()
_SCHEMA_ANNOTATION_KEYS = frozenset(
    {"const", "default", "description", "enum", "examples", "title"}
)
_SCHEMA_MAP_KEYS = frozenset({"$defs", "definitions", "dependentSchemas", "properties"})


def _bounded_json_size(value: Any, *, maximum: int, label: str) -> None:
    try:
        size = 0
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        for chunk in encoder.iterencode(value):
            size += len(chunk.encode("utf-8"))
            if size > maximum:
                raise ValueError(f"{label} exceeds the byte limit")
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ValueError) and str(exc).endswith("exceeds the byte limit"):
            raise
        raise ValueError(f"{label} must be bounded JSON") from exc


def _validate_state_schema_contract(schema: dict[str, Any]) -> None:
    nodes = 0

    def measure(value: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_STATE_SCHEMA_NODES:
            raise ValueError("widget stateSchema exceeds the node limit")
        if depth > _MAX_STATE_SCHEMA_DEPTH:
            raise ValueError("widget stateSchema exceeds the nesting limit")
        if isinstance(value, dict):
            if not all(isinstance(key, str) for key in value):
                raise ValueError("widget stateSchema contains a non-string key")
            for child in value.values():
                measure(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                measure(child, depth + 1)
        elif not isinstance(value, str | int | float | bool | type(None)):
            raise ValueError("widget stateSchema contains unsupported data")

    def inspect_schema(value: Any) -> None:
        if not isinstance(value, dict):
            return
        for reference_key in ("$ref", "$dynamicRef", "$recursiveRef"):
            reference = value.get(reference_key)
            if isinstance(reference, str) and not reference.startswith("#"):
                raise ValueError("widget stateSchema may use only local fragment references")
        identifier = value.get("$id")
        if isinstance(identifier, str) and identifier and not identifier.startswith("#"):
            raise ValueError("widget stateSchema may not establish an external base identifier")
        if "pattern" in value or "patternProperties" in value:
            raise ValueError("widget stateSchema may not use regular-expression keywords")
        for key, child in value.items():
            if key in _SCHEMA_ANNOTATION_KEYS:
                continue
            if key in _SCHEMA_MAP_KEYS and isinstance(child, dict):
                for nested in child.values():
                    inspect_schema(nested)
                continue
            if isinstance(child, dict):
                inspect_schema(child)
            elif isinstance(child, list):
                for nested in child:
                    inspect_schema(nested)

    measure(schema, 0)
    inspect_schema(schema)
    validate_local_reference_graph(
        schema,
        label="widget stateSchema",
        max_expanded_nodes=_MAX_STATE_SCHEMA_NODES,
    )
    _bounded_json_size(
        schema,
        maximum=_MAX_STATE_SCHEMA_BYTES,
        label="widget stateSchema",
    )


def validate_widget_state(schema: dict[str, Any], value: dict[str, Any]) -> None:
    """Validate state without exposing a network, file, or data URI retriever."""

    _validate_state_schema_contract(schema)
    _bounded_json_size(
        value,
        maximum=_MAX_WIDGET_STATE_BYTES,
        label="widget state",
    )
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise ValueError("widget stateSchema is invalid") from exc
    errors = sorted(
        jsonschema.Draft202012Validator(
            schema,
            registry=_LOCAL_SCHEMA_REGISTRY,
        ).iter_errors(value),
        key=lambda item: list(item.path),
    )
    if errors:
        raise ValueError(f"widget state is invalid: {errors[0].message}")


def validate_widget_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("widget manifest must be a JSON object")
    if value.get("schemaVersion") != 1:
        raise ValueError("widget schemaVersion must be 1")
    if value.get("kind") != "choice-grid":
        raise ValueError("only the choice-grid widget kind is currently supported")
    if not isinstance(value.get("title"), str) or not value["title"].strip():
        raise ValueError("widget title is required")
    presentation = value.get("presentation")
    if not isinstance(presentation, dict):
        raise ValueError("widget presentation is required")
    options = presentation.get("options")
    if not isinstance(options, list) or len(options) < 2:
        raise ValueError("widget presentation requires at least two options")
    option_ids: list[str] = []
    for option in options:
        if not isinstance(option, dict):
            raise ValueError("every widget option must be an object")
        option_id = option.get("id")
        label = option.get("label")
        if not isinstance(option_id, str) or not option_id.strip():
            raise ValueError("every widget option requires an ID")
        if not isinstance(label, str) or not label.strip():
            raise ValueError("every widget option requires a label")
        option_ids.append(option_id)
    if len(set(option_ids)) != len(option_ids):
        raise ValueError("widget option IDs must be unique")
    state_key = presentation.get("stateKey")
    if not isinstance(state_key, str) or not state_key.strip():
        raise ValueError("widget presentation.stateKey is required")
    state_schema = value.get("stateSchema")
    if not isinstance(state_schema, dict):
        raise ValueError("widget stateSchema is required")
    initial_state = value.get("initialState", {})
    if not isinstance(initial_state, dict):
        raise ValueError("widget initialState must be an object")
    validate_widget_state(state_schema, initial_state)
    return value


__all__ = ["WIDGET_MEDIA_TYPE", "validate_widget_manifest", "validate_widget_state"]
