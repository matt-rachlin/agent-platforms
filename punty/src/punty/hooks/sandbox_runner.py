"""Fixed-argv entrypoint for untrusted project Hooks inside the Podman sandbox."""

from __future__ import annotations

import argparse
import asyncio
import errno
import hashlib
import inspect
import json
import os
import stat
from pathlib import Path, PurePosixPath
from typing import Any

RESULT_PREFIX = "PUNTY_HOOK_RESULT="
MAX_RESULT_BYTES = 1_000_000
MAX_HANDLER_BYTES = 1_000_000
_RESULT_FIELDS = {
    "decision",
    "patch",
    "annotations",
    "messages",
    "artifact_refs",
    "reason",
    "evidence_refs",
    "approval_id",
}


def _handler_parts(reference: str) -> tuple[str, ...]:
    if not reference or "\\" in reference or "\x00" in reference:
        raise ValueError("Hook handler_ref is not a safe relative path")
    relative = PurePosixPath(reference)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise ValueError("Hook handler_ref is not a safe relative path")
    return relative.parts


_ACCESS_FAILURES = {
    errno.ELOOP: "must not traverse symbolic links",
    errno.ENOENT: "does not exist under the sandbox workspace root",
    errno.ENOTDIR: "has a path component that is not a directory",
    errno.EACCES: "is not readable by the sandbox user",
    errno.EPERM: "is not readable by the sandbox user",
    errno.EISDIR: "must resolve to a regular file",
    errno.ENAMETOOLONG: "is too long to open",
}


def _handler_access_error(error: OSError, root: Path, reference: str) -> ValueError:
    """Name the exact reason a pinned handler could not be opened.

    ``O_NOFOLLOW`` reports a symlinked component as ``ELOOP``, but a merely missing or
    unreadable file previously produced the same "symbolic links" message. That sends an
    operator hunting a containment violation that never happened, so every distinct
    ``errno`` now reports itself.
    """

    code = error.errno or 0
    detail = _ACCESS_FAILURES.get(
        code,
        f"could not be opened ({errno.errorcode.get(code, code)})",
    )
    return ValueError(f"Hook handler_ref {reference!r} {detail} ({root})")


def read_handler_source(root: Path, reference: str) -> tuple[Path, bytes]:
    """Read one regular file through no-follow directory descriptors exactly once."""

    parts = _handler_parts(reference)
    no_follow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if no_follow is None or directory is None:
        raise RuntimeError("Hook runner requires O_NOFOLLOW and O_DIRECTORY support")
    workspace = root.resolve(strict=True)
    descriptors: list[int] = []
    try:
        current = os.open(workspace, os.O_RDONLY | directory)
        descriptors.append(current)
        for part in parts[:-1]:
            current = os.open(
                part,
                os.O_RDONLY | directory | no_follow,
                dir_fd=current,
            )
            descriptors.append(current)
        source_fd = os.open(parts[-1], os.O_RDONLY | no_follow, dir_fd=current)
        descriptors.append(source_fd)
        metadata = os.fstat(source_fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("Hook handler_ref must resolve to a regular file")
        if metadata.st_size > MAX_HANDLER_BYTES:
            raise ValueError("Hook handler source exceeds the byte limit")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(source_fd, min(64 * 1024, MAX_HANDLER_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_HANDLER_BYTES:
                raise ValueError("Hook handler source exceeds the byte limit")
            chunks.append(chunk)
        return workspace.joinpath(*parts), b"".join(chunks)
    except OSError as exc:
        raise _handler_access_error(exc, workspace, reference) from exc
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def _handler_path(root: Path, reference: str) -> Path:
    path, _ = read_handler_source(root, reference)
    return path


def _validated_result(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Sandboxed Hook handle(request) must return an object")
    unknown = set(value) - _RESULT_FIELDS
    if unknown:
        raise ValueError("Sandboxed Hook returned unsupported result fields")
    decision = value.get("decision", "continue")
    if decision not in {"continue", "deny", "approval_required", "retry"}:
        raise ValueError("Sandboxed Hook returned an invalid decision")
    return {**value, "decision": decision}


async def run(request: dict[str, Any], root: Path | None = None) -> dict[str, Any]:
    workspace = (root or Path.cwd()).resolve()
    reference = str(request.get("handler_ref", ""))
    path, source = read_handler_source(workspace, reference)
    hook = request.get("hook")
    expected_hash = hook.get("handler_sha256") if isinstance(hook, dict) else None
    actual_hash = hashlib.sha256(source).hexdigest()
    if not isinstance(expected_hash, str) or expected_hash != actual_hash:
        raise ValueError("Sandboxed Hook handler does not match its immutable version pin")
    namespace: dict[str, Any] = {"__name__": "__harness_hook__", "__file__": str(path)}
    exec(compile(source, str(path), "exec"), namespace)  # noqa: S102 - sandbox boundary
    handler = namespace.get("handle")
    if not callable(handler):
        raise ValueError("Sandboxed Hook module must export handle(request)")
    value = handler(request)
    if inspect.isawaitable(value):
        value = await value
    return _validated_result(value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--request-json")
    parser.add_argument("--self-test", action="store_true")
    arguments = parser.parse_args(argv)
    if arguments.self_test:
        print("hook-runner-ready")
        return 0
    if arguments.request_json is None:
        raise ValueError("--request-json is required")
    request = json.loads(arguments.request_json)
    if not isinstance(request, dict):
        raise ValueError("Hook runner request must be an object")
    result = asyncio.run(run(request))
    encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
        raise ValueError("Hook result exceeds the byte limit")
    print(f"{RESULT_PREFIX}{encoded}")
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the sandbox CLI
    raise SystemExit(main())
