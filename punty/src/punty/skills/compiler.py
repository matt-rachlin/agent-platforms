from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import jsonschema
import yaml
from referencing import Registry
from yaml.tokens import AliasToken, AnchorToken

from punty.errors import InvalidDefinition, PolicyDenied
from punty.schema_security import (
    LocalSchemaReferenceError,
    validate_local_reference_graph,
)
from punty.skills.models import (
    CompiledSkill,
    SkillManifest,
    SkillPackagePayload,
    SkillScope,
)
from punty.skills.security import reject_sensitive_keys
from punty.store.base import dumps

_MAX_SKILL_SCHEMA_BYTES = 512_000
_MAX_SKILL_SCHEMA_DEPTH = 64
_MAX_SKILL_SCHEMA_NODES = 20_000
_LOCAL_SCHEMA_REGISTRY: Registry[Any] = Registry()
_SCHEMA_ANNOTATION_KEYS = frozenset(
    {"const", "default", "description", "enum", "examples", "title"}
)
_SCHEMA_MAP_KEYS = frozenset({"$defs", "definitions", "dependentSchemas", "properties"})


def _validate_skill_schema_contract(schema: dict[str, Any], *, label: str) -> None:
    """Reject schema features that could perform I/O or unbounded regex work."""

    nodes = 0

    def measure(value: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > _MAX_SKILL_SCHEMA_NODES:
            raise InvalidDefinition(f"{label} schema exceeds the node limit")
        if depth > _MAX_SKILL_SCHEMA_DEPTH:
            raise InvalidDefinition(f"{label} schema exceeds the nesting limit")
        if isinstance(value, dict):
            if not all(isinstance(key, str) for key in value):
                raise InvalidDefinition(f"{label} schema contains a non-string key")
            for child in value.values():
                measure(child, depth + 1)
        elif isinstance(value, list):
            for child in value:
                measure(child, depth + 1)
        elif not isinstance(value, str | int | float | bool | type(None)):
            raise InvalidDefinition(f"{label} schema contains unsupported data")

    def inspect_schema(value: Any) -> None:
        if not isinstance(value, dict):
            return
        for reference_key in ("$ref", "$dynamicRef", "$recursiveRef"):
            reference = value.get(reference_key)
            if isinstance(reference, str) and not reference.startswith("#"):
                raise InvalidDefinition(f"{label} schema may use only local fragment references")
        identifier = value.get("$id")
        if isinstance(identifier, str) and identifier and not identifier.startswith("#"):
            raise InvalidDefinition(f"{label} schema may not establish an external base identifier")
        if "pattern" in value or "patternProperties" in value:
            raise InvalidDefinition(f"{label} schema may not use regular-expression keywords")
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
    try:
        validate_local_reference_graph(
            schema,
            label=f"{label} schema",
            max_expanded_nodes=_MAX_SKILL_SCHEMA_NODES,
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
            if encoded_size > _MAX_SKILL_SCHEMA_BYTES:
                raise InvalidDefinition(f"{label} schema exceeds the byte limit")
    except (TypeError, ValueError) as exc:
        raise InvalidDefinition(f"{label} schema is not bounded JSON") from exc


def validate_local_skill_instance(
    instance: Any,
    schema: dict[str, Any],
    *,
    label: str,
) -> list[jsonschema.ValidationError]:
    """Validate with an empty registry so persisted schemas cannot retrieve URIs."""

    _validate_skill_schema_contract(schema, label=label)
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        raise InvalidDefinition(f"{label} schema is invalid") from exc
    return list(
        jsonschema.Draft202012Validator(
            schema,
            registry=_LOCAL_SCHEMA_REGISTRY,
        ).iter_errors(instance)
    )


class SkillCompiler:
    """Compile a bounded declarative package without executing package material."""

    EXECUTABLE_SUFFIXES = frozenset(
        {
            ".bat",
            ".bin",
            ".cmd",
            ".com",
            ".dll",
            ".dylib",
            ".exe",
            ".js",
            ".mjs",
            ".ps1",
            ".py",
            ".pyc",
            ".sh",
            ".so",
            ".ts",
            ".wasm",
        }
    )

    def __init__(
        self,
        *,
        max_files: int = 256,
        max_total_bytes: int = 2_000_000,
        max_file_bytes: int = 512_000,
        max_depth: int = 16,
        max_document_nodes: int = 20_000,
        reference_validator: Callable[[SkillManifest], None] | None = None,
        package_reviewer: Callable[[CompiledSkill], None] | None = None,
    ) -> None:
        self.max_files = max_files
        self.max_total_bytes = max_total_bytes
        self.max_file_bytes = max_file_bytes
        self.max_depth = max_depth
        self.max_document_nodes = max_document_nodes
        self.reference_validator = reference_validator
        self.package_reviewer = package_reviewer

    def compile_directory(
        self,
        package_root: Path,
        *,
        source_scope: SkillScope,
        workspace_trusted: bool,
    ) -> CompiledSkill:
        self.require_trust(source_scope, workspace_trusted)
        root = package_root.absolute()
        try:
            root_stat = root.lstat()
        except OSError as exc:
            raise InvalidDefinition(f"cannot inspect skill package: {exc}") from exc
        if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
            raise InvalidDefinition("skill package root must be a real directory, not a symlink")

        raw_files = self._read_directory(root)
        manifest_bytes = raw_files.get("skill.yaml")
        if manifest_bytes is None:
            raise InvalidDefinition("skill package must contain skill.yaml")
        try:
            manifest_text = manifest_bytes.decode("utf-8")
            if any(
                isinstance(token, AliasToken | AnchorToken) for token in yaml.scan(manifest_text)
            ):
                raise InvalidDefinition("YAML anchors and aliases are forbidden in skill.yaml")
            loaded = yaml.safe_load(manifest_text)
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise InvalidDefinition(f"skill.yaml is not safe UTF-8 YAML: {exc}") from exc
        if not isinstance(loaded, Mapping):
            raise InvalidDefinition("skill.yaml must contain a mapping")
        manifest = self._validate_manifest(dict(loaded), source_scope)
        text_files: dict[str, str] = {}
        for name, value in raw_files.items():
            if name == "skill.yaml":
                continue
            try:
                text_files[name] = value.decode("utf-8")
            except UnicodeDecodeError:
                # Bounded non-executable binary assets may be hashed and retained by
                # an archive adapter, but can never be interpreted as instructions.
                continue
        return self._compile(manifest, text_files, raw_files)

    def compile_payload(
        self,
        package: SkillPackagePayload,
        *,
        source_scope: SkillScope,
        workspace_trusted: bool,
    ) -> CompiledSkill:
        self.require_trust(source_scope, workspace_trusted)
        self._validate_package_shape(package.files)
        manifest = self._validate_manifest(package.manifest, source_scope)
        manifest_raw = yaml.safe_dump(package.manifest, sort_keys=True).encode("utf-8")
        self._validate_file("skill.yaml", manifest_raw, executable=False)
        encoded: dict[str, bytes] = {}
        total = len(manifest_raw)
        for name, value in package.files.items():
            raw = value.encode("utf-8")
            self._validate_file(name, raw, executable=False)
            total += len(raw)
            if total > self.max_total_bytes:
                raise InvalidDefinition("skill package exceeds the total byte limit")
            encoded[name] = raw
        encoded["skill.yaml"] = manifest_raw
        return self._compile(manifest, dict(package.files), encoded)

    @staticmethod
    def require_trust(source_scope: SkillScope, workspace_trusted: bool) -> None:
        if source_scope in {SkillScope.WORKSPACE, SkillScope.RUN} and not workspace_trusted:
            raise PolicyDenied(
                "workspace and run-local skill packages cannot be discovered, compiled, or invoked before workspace trust"
            )

    _require_trust = require_trust

    def _read_directory(self, root: Path) -> dict[str, bytes]:
        files: dict[str, bytes] = {}
        total = 0
        pending: list[tuple[Path, int]] = [(root, 0)]
        while pending:
            directory, depth = pending.pop()
            if depth > self.max_depth:
                raise InvalidDefinition("skill package exceeds the directory depth limit")
            try:
                with os.scandir(directory) as iterator:
                    entries = sorted(iterator, key=lambda item: item.name)
            except OSError as exc:
                raise InvalidDefinition(f"cannot inspect skill package directory: {exc}") from exc
            for entry in entries:
                try:
                    metadata = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise InvalidDefinition(
                        f"cannot inspect package entry {entry.name!r}: {exc}"
                    ) from exc
                relative = Path(entry.path).relative_to(root).as_posix()
                self._safe_relative_path(relative)
                if stat.S_ISLNK(metadata.st_mode):
                    raise InvalidDefinition(
                        f"symbolic links are forbidden in skill packages: {relative}"
                    )
                if stat.S_ISDIR(metadata.st_mode):
                    pending.append((Path(entry.path), depth + 1))
                    continue
                if not stat.S_ISREG(metadata.st_mode):
                    raise InvalidDefinition(f"non-regular package entry is forbidden: {relative}")
                if len(files) >= self.max_files:
                    raise InvalidDefinition("skill package exceeds the file count limit")
                if metadata.st_size > self.max_file_bytes:
                    raise InvalidDefinition(
                        f"skill package file exceeds the byte limit: {relative}"
                    )
                if metadata.st_mode & 0o111:
                    raise InvalidDefinition(f"executable package file is forbidden: {relative}")
                flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
                try:
                    descriptor = os.open(entry.path, flags)
                    try:
                        opened = os.fstat(descriptor)
                        if not stat.S_ISREG(opened.st_mode):
                            raise InvalidDefinition(
                                f"package entry changed while being inspected: {relative}"
                            )
                        if opened.st_mode & 0o111:
                            raise InvalidDefinition(
                                f"executable package file is forbidden: {relative}"
                            )
                        with os.fdopen(descriptor, "rb", closefd=False) as stream:
                            raw = stream.read(self.max_file_bytes + 1)
                    finally:
                        os.close(descriptor)
                except OSError as exc:
                    raise InvalidDefinition(
                        f"cannot safely read package file {relative!r}: {exc}"
                    ) from exc
                self._validate_file(relative, raw, executable=False)
                total += len(raw)
                if total > self.max_total_bytes:
                    raise InvalidDefinition("skill package exceeds the total byte limit")
                files[relative] = raw
        return files

    def _validate_package_shape(self, files: Mapping[str, str]) -> None:
        if len(files) + 1 > self.max_files:
            raise InvalidDefinition("skill package exceeds the file count limit")
        for name in files:
            self._safe_relative_path(name)

    def _validate_file(self, name: str, raw: bytes, *, executable: bool) -> None:
        self._safe_relative_path(name)
        if len(raw) > self.max_file_bytes:
            raise InvalidDefinition(f"skill package file exceeds the byte limit: {name}")
        if executable or PurePosixPath(name).suffix.lower() in self.EXECUTABLE_SUFFIXES:
            raise InvalidDefinition(f"executable material is forbidden in a skill package: {name}")

    @staticmethod
    def _safe_relative_path(value: str) -> str:
        if not value or "\\" in value or "\x00" in value:
            raise InvalidDefinition(f"unsafe package path: {value!r}")
        path = PurePosixPath(value)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
            raise InvalidDefinition(f"unsafe package path: {value!r}")
        return value

    @staticmethod
    def _decode_text(name: str, raw: bytes) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidDefinition(f"skill package file is not UTF-8 text: {name}") from exc

    def _validate_manifest(
        self, value: Mapping[str, Any], source_scope: SkillScope
    ) -> SkillManifest:
        self._validate_document(value, "skill manifest")
        try:
            manifest = SkillManifest.model_validate(value)
        except ValueError as exc:
            raise InvalidDefinition(f"invalid skill manifest: {exc}") from exc
        if manifest.scope is not source_scope:
            raise InvalidDefinition(
                f"manifest scope {manifest.scope.value!r} does not match source scope {source_scope.value!r}"
            )
        if manifest.namespace is not None and manifest.namespace is not manifest.scope:
            raise InvalidDefinition("a skill namespace must match its declared scope")
        reject_sensitive_keys(manifest.model_dump(mode="json"), label="skill manifest")
        if self.reference_validator is not None:
            self.reference_validator(manifest)
        return manifest

    def _compile(
        self,
        manifest: SkillManifest,
        text_files: Mapping[str, str],
        encoded_files: Mapping[str, bytes],
    ) -> CompiledSkill:
        entrypoint = self._reference(manifest.instructions.entrypoint)
        if entrypoint not in text_files:
            raise InvalidDefinition(f"instruction entrypoint does not exist: {entrypoint}")
        modules: dict[str, str] = {}
        for module_ref in manifest.instructions.modules:
            module = self._reference(module_ref)
            if module not in text_files:
                raise InvalidDefinition(f"instruction module does not exist: {module}")
            modules[module] = text_files[module]

        arguments_schema = self._load_schema(manifest.arguments_schema, text_files, "arguments")
        result_schema = self._load_schema(manifest.result_schema, text_files, "result")
        file_hashes = {
            name: hashlib.sha256(raw).hexdigest() for name, raw in sorted(encoded_files.items())
        }
        canonical = {
            "manifest": manifest.model_dump(mode="json"),
            "instruction_text": text_files[entrypoint],
            "modules": modules,
            "arguments_schema": arguments_schema,
            "result_schema": result_schema,
            "file_hashes": file_hashes,
        }
        content_hash = hashlib.sha256(dumps(canonical).encode("utf-8")).hexdigest()
        compiled = CompiledSkill(
            manifest=manifest,
            instruction_text=text_files[entrypoint],
            modules=modules,
            arguments_schema=arguments_schema,
            result_schema=result_schema,
            file_hashes=file_hashes,
            content_hash=content_hash,
        )
        self._default_package_review(compiled)
        if self.package_reviewer is not None:
            self.package_reviewer(compiled)
        return compiled

    @staticmethod
    def _default_package_review(compiled: CompiledSkill) -> None:
        source = compiled.manifest.provenance.get("source")
        if not isinstance(source, str) or not source.strip():
            raise InvalidDefinition("skill provenance must name a non-empty source")
        signature = compiled.manifest.signature
        if signature is not None:
            algorithm = signature.get("algorithm")
            value = signature.get("value")
            if not isinstance(algorithm, str) or not algorithm:
                raise InvalidDefinition("skill signature metadata requires algorithm")
            if not isinstance(value, str) or not value:
                raise InvalidDefinition("skill signature metadata requires value")

    def _reference(self, value: str) -> str:
        self._safe_relative_path(value)
        if PurePosixPath(value).suffix.lower() in self.EXECUTABLE_SUFFIXES:
            raise InvalidDefinition(f"executable reference is forbidden: {value}")
        return value

    def _load_schema(
        self,
        value: dict[str, Any] | str,
        files: Mapping[str, str],
        label: str,
    ) -> dict[str, Any]:
        if isinstance(value, str):
            reference = self._reference(value)
            source = files.get(reference)
            if source is None:
                raise InvalidDefinition(f"{label} schema does not exist: {reference}")
            try:
                decoded = json.loads(source)
            except json.JSONDecodeError as exc:
                raise InvalidDefinition(f"{label} schema is not valid JSON: {exc}") from exc
        else:
            decoded = value
        if not isinstance(decoded, dict):
            raise InvalidDefinition(f"{label} schema must be a JSON object")
        self._validate_document(decoded, f"{label} schema")
        _validate_skill_schema_contract(decoded, label=label)
        try:
            jsonschema.Draft202012Validator.check_schema(decoded)
        except jsonschema.SchemaError as exc:
            raise InvalidDefinition(f"{label} schema is invalid") from exc
        return decoded

    def _validate_document(self, value: Any, label: str) -> None:
        nodes = 0
        pending: list[tuple[Any, int]] = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            nodes += 1
            if nodes > self.max_document_nodes:
                raise InvalidDefinition(f"{label} exceeds the node limit")
            if depth > self.max_depth * 4:
                raise InvalidDefinition(f"{label} exceeds the nesting limit")
            if isinstance(item, dict):
                if not all(isinstance(key, str) for key in item):
                    raise InvalidDefinition(f"{label} contains a non-string mapping key")
                pending.extend((nested, depth + 1) for nested in item.values())
            elif isinstance(item, list):
                pending.extend((nested, depth + 1) for nested in item)
            elif not isinstance(item, str | int | float | bool | type(None)):
                raise InvalidDefinition(f"{label} contains unsupported data")


__all__ = ["SkillCompiler", "validate_local_skill_instance"]
