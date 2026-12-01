from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from typing import Any

import jsonschema
from pydantic import ValidationError
from referencing import Registry

from punty.errors import InvalidDefinition
from punty.hooks.enforcement import is_observer_lifecycle
from punty.hooks.models import FailurePolicy, HookManifest, HookScope, LifecyclePoint
from punty.schema_security import (
    LocalSchemaReferenceError,
    validate_local_reference_graph,
)

_MAX_HOOK_SCHEMA_BYTES = 131_072
_MAX_HOOK_SCHEMA_DEPTH = 32
_MAX_HOOK_SCHEMA_NODES = 4_096
_LOCAL_SCHEMA_REGISTRY: Registry[Any] = Registry()
_SCHEMA_ANNOTATION_KEYS = frozenset(
    {"const", "default", "description", "enum", "examples", "title"}
)
_SCHEMA_MAP_KEYS = frozenset({"$defs", "definitions", "dependentSchemas", "properties"})


def _validate_hook_schema_contract(
    schema: dict[str, Any],
    *,
    label: str,
) -> None:
    nodes = 0

    def measure(value: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_HOOK_SCHEMA_NODES:
            raise InvalidDefinition(f"Hook {label} schema exceeds the node limit")
        if depth > _MAX_HOOK_SCHEMA_DEPTH:
            raise InvalidDefinition(f"Hook {label} schema exceeds the depth limit")
        if isinstance(value, dict):
            for child in value.values():
                measure(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                measure(child, depth + 1)

    def inspect_schema(value: Any) -> None:
        if not isinstance(value, dict):
            return
        for reference_key in ("$ref", "$dynamicRef", "$recursiveRef"):
            reference = value.get(reference_key)
            if isinstance(reference, str) and not reference.startswith("#"):
                raise InvalidDefinition(
                    f"Hook {label} schema may use only local fragment references"
                )
        identifier = value.get("$id")
        if isinstance(identifier, str) and identifier and not identifier.startswith("#"):
            raise InvalidDefinition(
                f"Hook {label} schema may not establish an external base identifier"
            )
        if "pattern" in value or "patternProperties" in value:
            raise InvalidDefinition(f"Hook {label} schema may not use regular-expression keywords")
        for key, child in value.items():
            if key in _SCHEMA_ANNOTATION_KEYS:
                continue
            if key in _SCHEMA_MAP_KEYS and isinstance(child, dict):
                for nested in child.values():
                    inspect_schema(nested)
                continue
            if key == "patternProperties" and isinstance(child, dict):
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
    try:
        validate_local_reference_graph(
            schema,
            label=f"Hook {label} schema",
            max_expanded_nodes=_MAX_HOOK_SCHEMA_NODES,
        )
    except LocalSchemaReferenceError as exc:
        raise InvalidDefinition(str(exc)) from exc
    try:
        encoded_size = 0
        encoder = json.JSONEncoder(
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        for chunk in encoder.iterencode(schema):
            encoded_size += len(chunk.encode("utf-8"))
            if encoded_size > _MAX_HOOK_SCHEMA_BYTES:
                raise InvalidDefinition(f"Hook {label} schema exceeds the byte limit")
    except (TypeError, ValueError) as exc:
        raise InvalidDefinition(f"Hook {label} schema is not bounded JSON") from exc


def validate_local_hook_instance(instance: Any, schema: dict[str, Any]) -> None:
    """Validate with a registry that has no network, file, or data retrieval port."""

    # Persisted definitions may predate the compiler's current safety contract. Recheck
    # the immutable schema at the execution boundary before jsonschema can interpret it.
    _validate_hook_schema_contract(
        schema,
        label="runtime",
    )
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise InvalidDefinition(f"Invalid Hook runtime schema: {exc.message}") from exc
    jsonschema.Draft202012Validator(
        schema,
        registry=_LOCAL_SCHEMA_REGISTRY,
    ).validate(instance)


class HookCycleError(InvalidDefinition):
    def __init__(self, hook_ids: list[str]) -> None:
        super().__init__(
            "Hook ordering contains a dependency cycle",
            {"hook_ids": sorted(hook_ids)},
        )


class HookCompiler:
    """Compile immutable hook manifests and derive deterministic execution order."""

    def compile(self, value: dict[str, Any]) -> tuple[HookManifest, str]:
        try:
            manifest = HookManifest.model_validate(value)
            _validate_hook_schema_contract(
                manifest.input_schema,
                label="input",
            )
            _validate_hook_schema_contract(
                manifest.output_schema,
                label="output",
            )
            jsonschema.Draft202012Validator.check_schema(manifest.input_schema)
            jsonschema.Draft202012Validator.check_schema(manifest.output_schema)
        except (ValidationError, jsonschema.SchemaError) as exc:
            raise InvalidDefinition(f"Invalid Hook definition: {exc}") from exc
        if (
            manifest.failure_policy is FailurePolicy.APPROVAL
            and manifest.lifecycle_point is not LifecyclePoint.COMMAND_BEFORE_VALIDATE
        ):
            raise InvalidDefinition(
                "approval failure policy requires a durable command.before_validate resumer"
            )
        # An observer point runs after its authority boundary has already completed and
        # its producer dispatches it without waiting, so no failure there can stop the
        # operation. Accepting ``fail_closed`` would let an operator register a gate that
        # cannot gate; the constraint is refused at definition time instead of being
        # silently discarded at dispatch time.
        if manifest.failure_policy is FailurePolicy.FAIL_CLOSED and is_observer_lifecycle(
            manifest.lifecycle_point
        ):
            raise InvalidDefinition(
                f"{manifest.lifecycle_point.value} is an observer-only lifecycle point: its "
                "authority boundary has already completed, so a Hook failure there cannot "
                "stop the operation. Declare fail_open, or move the Hook to the "
                "corresponding before-point gate.",
                {
                    "lifecycle_point": manifest.lifecycle_point.value,
                    "failure_policy": manifest.failure_policy.value,
                    "observer_only": True,
                    "supported_failure_policies": [FailurePolicy.FAIL_OPEN.value],
                },
            )
        canonical = json.dumps(
            manifest.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return manifest, hashlib.sha256(canonical).hexdigest()

    def order(self, manifests: list[HookManifest]) -> list[HookManifest]:
        identifiers = [manifest.hook_id for manifest in manifests]
        if len(identifiers) != len(set(identifiers)):
            raise InvalidDefinition("Hook order contains duplicate hook IDs")
        by_id = {manifest.hook_id: manifest for manifest in manifests}
        classes: dict[int, list[HookManifest]] = defaultdict(list)
        for manifest in manifests:
            classes[self.ordering_rank(manifest)].append(manifest)
        ordered: list[HookManifest] = []
        for rank in sorted(classes):
            members = classes[rank]
            member_ids = {manifest.hook_id for manifest in members}
            edges: dict[str, set[str]] = {hook_id: set() for hook_id in member_ids}
            indegree = {hook_id: 0 for hook_id in member_ids}
            for manifest in members:
                for dependency in manifest.after:
                    self._add_dependency(
                        dependency,
                        manifest.hook_id,
                        manifest,
                        by_id,
                        member_ids,
                        edges,
                        indegree,
                    )
                for dependent in manifest.before:
                    self._add_dependency(
                        manifest.hook_id,
                        dependent,
                        manifest,
                        by_id,
                        member_ids,
                        edges,
                        indegree,
                    )
            ready = sorted(
                (by_id[hook_id] for hook_id, degree in indegree.items() if degree == 0),
                key=self._stable_key,
            )
            class_order: list[HookManifest] = []
            while ready:
                current = ready.pop(0)
                class_order.append(current)
                for dependent in sorted(edges[current.hook_id]):
                    indegree[dependent] -= 1
                    if indegree[dependent] == 0:
                        ready.append(by_id[dependent])
                        ready.sort(key=self._stable_key)
            if len(class_order) != len(members):
                raise HookCycleError(
                    [hook_id for hook_id, degree in indegree.items() if degree > 0]
                )
            ordered.extend(class_order)
        return ordered

    @staticmethod
    def ordering_rank(manifest: HookManifest) -> int:
        source = str(manifest.provenance.get("source", ""))
        mandatory = bool(manifest.provenance.get("mandatory", False))
        if manifest.scope is HookScope.SYSTEM and (mandatory or source == "builtin"):
            return 0
        if manifest.scope is HookScope.WORKSPACE:
            return 1
        if manifest.scope is HookScope.USER:
            return 2
        return 3

    @staticmethod
    def ordering_class(manifest: HookManifest) -> str:
        return ("platform", "workspace", "user", "plugin")[HookCompiler.ordering_rank(manifest)]

    @staticmethod
    def trust_class(manifest: HookManifest) -> str:
        if manifest.scope is HookScope.WORKSPACE:
            return "project_local"
        if manifest.execution.mode.value == "builtin":
            return "trusted_builtin"
        return "external"

    def _add_dependency(
        self,
        source: str,
        target: str,
        owner: HookManifest,
        all_hooks: dict[str, HookManifest],
        member_ids: set[str],
        edges: dict[str, set[str]],
        indegree: dict[str, int],
    ) -> None:
        if source not in all_hooks or target not in all_hooks:
            missing = source if source not in all_hooks else target
            raise InvalidDefinition(
                f"Hook {owner.hook_id} references unknown ordering dependency {missing}"
            )
        if source not in member_ids or target not in member_ids:
            raise InvalidDefinition(
                "Hook dependencies cannot override platform/workspace/user/plugin ordering classes"
            )
        if target not in edges[source]:
            edges[source].add(target)
            indegree[target] += 1

    @staticmethod
    def _stable_key(manifest: HookManifest) -> tuple[int, str]:
        return manifest.priority, manifest.hook_id


__all__ = ["HookCompiler", "HookCycleError", "validate_local_hook_instance"]
