from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import AsyncIterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from punty.errors import PolicyDenied, PuntyError
from punty.hooks.dispatch import (
    HookDispatch,
    HookProducerHealth,
    dispatch_before,
    dispatch_observer,
    producer_health,
)
from punty.hooks.models import HookInvocationContext, LifecyclePoint

#: Directory names the workspace file surface never lists, exports, or traverses.
#: Compared case-insensitively so a ``.GIT`` directory on a case-insensitive host
#: cannot be listed here while ``_reject_reserved_metadata`` refuses to open it.
EXCLUDED_DIRECTORY_NAMES = frozenset({".git", ".venv", "node_modules", "__pycache__"})

DEFAULT_LISTING_LIMIT = 500
MAX_LISTING_LIMIT = 5_000


def is_excluded_entry_name(name: str) -> bool:
    return name.casefold() in EXCLUDED_DIRECTORY_NAMES


class WorkspaceFileTooLarge(ValueError):
    """A bounded workspace transfer exceeded its explicit byte ceiling."""


class WorkspaceContentTooLarge(PuntyError):
    """A bounded transfer exceeded its ceiling and must answer 413, not 422."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            code="content_too_large",
            title="Content exceeds the transfer limit",
            detail=detail,
            status_code=413,
        )


class WorkspaceFileNotText(PuntyError):
    """A text read named a file that is not decodable UTF-8 text."""

    def __init__(self, relative: str) -> None:
        super().__init__(
            code="file_not_text",
            title="File is not UTF-8 text",
            detail=(
                f"Workspace file {relative!r} is not valid UTF-8 text. Fetch it from "
                "GET /api/v1/workspaces/{workspace_id}/files/download instead."
            ),
            status_code=415,
            extra={"path": relative},
        )


@dataclass(frozen=True, slots=True)
class WorkspaceFileListing:
    """One deterministic, explicitly bounded page of a workspace file walk.

    ``truncated`` mirrors the repository convention already used by
    ``WorkspaceGitStatusView``/``WorkspaceGitDiffView``: a bounded projection always
    says whether the bound was reached, and ``next_offset`` names the continuation.
    """

    path: str
    entries: list[dict[str, Any]]
    limit: int
    offset: int
    truncated: bool
    next_offset: int | None


class WorkspaceManager:
    MAX_PROMOTION_BYTES = 2_000_000
    MAX_TEXT_WRITE_BYTES = 2_000_000
    _RESERVED_METADATA_COMPONENTS = frozenset({".git"})

    def __init__(
        self,
        root: Path,
        allowed_roots: tuple[Path, ...] | None = None,
        hooks: HookDispatch | None = None,
    ) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.hooks = hooks
        self.allowed_roots = tuple(
            dict.fromkeys(item.expanduser().resolve() for item in (allowed_roots or (self.root,)))
        )

    def bind_hook_dispatcher(self, hooks: HookDispatch) -> None:
        self.hooks = hooks

    def hook_producer_health(self) -> list[HookProducerHealth]:
        promotion_unavailable = (
            "WorkspaceManager has not been bound to the application Hook authority"
        )
        health = [
            producer_health(
                point,
                "WorkspaceManager.promote_file_governed",
                self.hooks,
                unavailable_reason=promotion_unavailable,
                degraded_reason=(
                    "the governed promotion facade is available, but no operator or "
                    "integration-owner promotion command is composed; agent-to-primary "
                    "workspace promotion is disabled by Git main protection"
                ),
            )
            for point in (
                LifecyclePoint.ARTIFACT_BEFORE_PROMOTE,
                LifecyclePoint.ARTIFACT_AFTER_PROMOTE,
            )
        ]
        unavailable = (
            "WorkspaceManager owns path authorization, not an authoritative workspace "
            "open/close state transition; compose these points at ControlService startup "
            "and shutdown boundaries"
        )
        health.extend(
            HookProducerHealth(
                lifecycle_point=point,
                owner="WorkspaceManager",
                status="unavailable",
                reason=unavailable,
            )
            for point in (
                LifecyclePoint.WORKSPACE_BEFORE_OPEN,
                LifecyclePoint.WORKSPACE_AFTER_OPEN,
                LifecyclePoint.WORKSPACE_BEFORE_CLOSE,
            )
        )
        return health

    def authorize_workspace_root(self, root: Path) -> Path:
        """Resolve a workspace root below an operator-configured host boundary."""

        candidate = root.expanduser().resolve()
        if not any(
            candidate == allowed or allowed in candidate.parents for allowed in self.allowed_roots
        ):
            raise PolicyDenied(
                f"Workspace root {candidate} is outside PUNTY_WORKSPACE_ALLOWED_ROOTS"
            )
        return candidate

    def workspace_path(self, workspace_id: str) -> Path:
        path = (self.root / workspace_id).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @staticmethod
    def resolve_under(root: Path, relative: str | Path) -> Path:
        WorkspaceManager._reject_reserved_metadata(relative)
        root = root.resolve()
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise PolicyDenied(f"Path {relative!r} escapes authorized root {root}.") from exc
        return candidate

    @staticmethod
    def _reject_reserved_metadata(relative: str | Path) -> None:
        if any(
            part.casefold() in WorkspaceManager._RESERVED_METADATA_COMPONENTS
            for part in Path(relative).parts
        ):
            raise PolicyDenied("Workspace Git metadata is reserved to GitWorkspaceService")

    @staticmethod
    def _walk_entries(root: Path, base: Path) -> Iterator[dict[str, Any]]:
        """Yield every listable entry below ``base`` in one stable total order.

        Entries are emitted depth-first in per-directory name order, so the same tree
        always produces the same sequence and ``offset``/``limit`` name a stable page.
        ``os.scandir`` order is arbitrary, so it is sorted explicitly.
        """

        def level(directory: Path) -> list[os.DirEntry[str]]:
            try:
                with os.scandir(directory) as scan:
                    listable = [entry for entry in scan if not is_excluded_entry_name(entry.name)]
            except OSError:
                return []
            # Reversed so the stack pops in ascending name order.
            return sorted(listable, key=lambda entry: entry.name, reverse=True)

        # An explicit stack keeps a deep tree from exhausting the interpreter stack.
        pending: list[list[os.DirEntry[str]]] = [level(base)]
        while pending:
            if not pending[-1]:
                pending.pop()
                continue
            entry = pending[-1].pop()
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            path = Path(entry.path)
            is_directory = stat.S_ISDIR(metadata.st_mode)
            is_symlink = stat.S_ISLNK(metadata.st_mode)
            yield {
                "path": str(path.relative_to(root)),
                "kind": ("symlink" if is_symlink else ("directory" if is_directory else "file")),
                # Never follow a symlink merely to produce listing metadata.
                "size_bytes": 0 if is_directory or is_symlink else metadata.st_size,
                "modified_ns": metadata.st_mtime_ns,
            }
            if is_directory and not is_symlink:
                pending.append(level(path))

    def list_page(
        self,
        root: Path,
        relative: str = ".",
        *,
        limit: int = DEFAULT_LISTING_LIMIT,
        offset: int = 0,
    ) -> WorkspaceFileListing:
        """Return one bounded page of the workspace walk with explicit truncation."""

        if limit < 1 or limit > MAX_LISTING_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_LISTING_LIMIT}")
        if offset < 0:
            raise ValueError("offset may not be negative")
        root = self.authorize_workspace_root(root)
        base = self.resolve_under(root, relative)
        entries: list[dict[str, Any]] = []
        truncated = False
        if base.exists():
            for index, entry in enumerate(self._walk_entries(root, base)):
                if index < offset:
                    continue
                if len(entries) == limit:
                    # One probe past the page proves more entries exist without
                    # materializing the remainder of the tree.
                    truncated = True
                    break
                entries.append(entry)
        return WorkspaceFileListing(
            path=str(relative),
            entries=entries,
            limit=limit,
            offset=offset,
            truncated=truncated,
            next_offset=offset + len(entries) if truncated else None,
        )

    def list_files(
        self,
        root: Path,
        relative: str = ".",
        limit: int = DEFAULT_LISTING_LIMIT,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return self.list_page(root, relative, limit=limit, offset=offset).entries

    def read_text(self, root: Path, relative: str, max_bytes: int = 2_000_000) -> str:
        source, _size = self.open_regular_file(root, relative, max_bytes=max_bytes)
        with source:
            content = source.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte read limit")
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError as exc:
            # A raw codec message is not a domain answer; name the binary route instead.
            raise WorkspaceFileNotText(str(relative)) from exc

    def write_text(
        self,
        root: Path,
        relative: str,
        content: str,
        *,
        max_bytes: int = MAX_TEXT_WRITE_BYTES,
    ) -> dict[str, Any]:
        encoded = content.encode("utf-8")
        if len(encoded) > max_bytes:
            raise WorkspaceFileTooLarge(
                f"Text write exceeds the {max_bytes} byte limit; use streamed upload instead"
            )
        return self.write_bytes_atomic(
            root,
            relative,
            encoded,
            overwrite=True,
            max_bytes=max_bytes,
        )

    @classmethod
    def _open_parent_dirfd(cls, root: Path, relative: str | Path, *, label: str) -> tuple[int, str]:
        """Open the parent directory of ``relative`` without ever following a symlink.

        Path-based containment alone is racy: an agent that can write inside the
        workspace can swap a parent component for a symlink between the check and the
        operation, so a later syscall resolves outside the root. Walking the path with
        ``O_NOFOLLOW|O_DIRECTORY`` descriptors and acting relative to the final
        descriptor removes that window entirely — the kernel refuses the open the moment
        a component is a symlink, and the returned descriptor keeps pointing at the
        directory that was actually validated.

        The caller owns the returned descriptor and must close it.
        """
        path = cls._strict_relative_path(relative, label=label)
        parent_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in path.parts[:-1]:
                try:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=parent_fd,
                    )
                except FileNotFoundError:
                    raise FileNotFoundError(str(relative)) from None
                except OSError as exc:
                    # A symlinked component fails with ENOTDIR under O_DIRECTORY|
                    # O_NOFOLLOW on Linux and ELOOP elsewhere, and a plain file
                    # component also fails with ENOTDIR. Ask the kernel which it was
                    # rather than inferring it from errno.
                    cls._raise_component_denial(part, parent_fd, relative, label, exc)
                os.close(parent_fd)
                parent_fd = next_fd
        except BaseException:
            os.close(parent_fd)
            raise
        return parent_fd, path.name

    @staticmethod
    def _raise_component_denial(
        part: str,
        parent_fd: int,
        relative: str | Path,
        label: str,
        cause: OSError,
    ) -> None:
        try:
            mode = os.lstat(part, dir_fd=parent_fd).st_mode
        except OSError:
            raise FileNotFoundError(str(relative)) from None
        if stat.S_ISLNK(mode):
            raise PolicyDenied(f"{label} may not traverse symbolic links") from cause
        raise NotADirectoryError(str(relative)) from cause

    def delete_file(self, root: Path, relative: str) -> dict[str, Any]:
        root = self.authorize_workspace_root(root)
        # Validate the textual path first so obvious traversal is refused with the same
        # error as every other file route, then perform the removal against a descriptor
        # chain that a concurrent symlink swap cannot redirect.
        relative_path = self._strict_relative_path(relative, label="path")
        parent_fd, name = self._open_parent_dirfd(root, relative_path, label="path")
        try:
            mode = os.lstat(name, dir_fd=parent_fd).st_mode
            if stat.S_ISLNK(mode):
                raise PolicyDenied("path may not name a symbolic link")
            if not stat.S_ISREG(mode):
                raise ValueError("path must name one regular file")
            os.unlink(name, dir_fd=parent_fd)
        except FileNotFoundError:
            raise FileNotFoundError(str(relative)) from None
        finally:
            os.close(parent_fd)
        return {"path": str(relative_path), "deleted": True}

    @classmethod
    def _strict_relative_path(
        cls,
        relative: str | Path,
        *,
        label: str,
    ) -> Path:
        """Return a simple relative path suitable for a security boundary.

        ``resolve_under`` is convenient for ordinary workspace access. Promotion is
        a stronger boundary because an isolated agent is publishing into the shared
        workspace, so ambiguous absolute/traversal paths are rejected rather than
        merely normalized.
        """

        path = Path(relative)
        if path.is_absolute() or not path.parts or any(part == ".." for part in path.parts):
            raise PolicyDenied(f"{label} must be a relative path without '..' components")
        cls._reject_reserved_metadata(path)
        return path

    @classmethod
    def _regular_file_without_symlinks(
        cls,
        root: Path,
        relative: str | Path,
        *,
        label: str,
    ) -> Path:
        root = root.resolve()
        path = cls._strict_relative_path(relative, label=label)
        current = root
        for part in path.parts:
            current = current / part
            if current.is_symlink():
                raise PolicyDenied(f"{label} may not traverse symbolic links")
        candidate = cls.resolve_under(root, path)
        try:
            mode = candidate.stat(follow_symlinks=False).st_mode
        except FileNotFoundError:
            raise FileNotFoundError(str(relative)) from None
        if not stat.S_ISREG(mode):
            raise ValueError(f"{label} must name one regular file")
        return candidate

    @staticmethod
    def _reject_portable_hostile_name(relative: str | Path, *, label: str) -> None:
        """Refuse a write whose name cannot be represented in a portable archive.

        A backslash is a legal Linux filename byte but is a directory separator in ZIP
        consumers on Windows, so a name containing one is a traversal primitive the
        moment the workspace is exported. The harness therefore refuses to *create*
        such a name; reads, listings, deletes, and export skips still work on one that
        arrives from outside the API (a checkout, a tool, or a pre-existing tree).
        """

        if "\\" in str(relative):
            raise PolicyDenied(
                f"{label} may not contain a backslash; it is a path separator for "
                "archive consumers and is refused at write time"
            )

    @classmethod
    def _safe_target(cls, root: Path, relative: str | Path) -> Path:
        root = root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        cls._reject_portable_hostile_name(relative, label="target_path")
        path = cls._strict_relative_path(relative, label="target_path")
        current = root
        for part in path.parts[:-1]:
            current = current / part
            if current.is_symlink():
                raise PolicyDenied("target_path may not traverse symbolic links")
            if current.exists() and not current.is_dir():
                raise NotADirectoryError(str(current))
            current.mkdir(exist_ok=True)
        target = current / path.name
        if target.is_symlink():
            raise PolicyDenied("target_path may not name a symbolic link")
        cls.resolve_under(root, path)
        return target

    def promote_file(
        self,
        source_root: Path,
        source_relative: str,
        target_root: Path,
        target_relative: str,
        *,
        overwrite: bool,
        max_bytes: int = MAX_PROMOTION_BYTES,
    ) -> dict[str, Any]:
        """Atomically publish one bounded regular file into a shared workspace.

        The source must be a real file in the agent's isolated workspace. Neither
        side may contain a symlink component. A same-directory temporary file keeps
        readers from observing a partial copy; the no-overwrite path uses a hard-link
        install so the refusal is atomic as well.
        """

        source_root = self.authorize_workspace_root(source_root)
        target_root = self.authorize_workspace_root(target_root)
        source = self._regular_file_without_symlinks(
            source_root, source_relative, label="source_path"
        )
        open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        source_fd = os.open(source, open_flags)
        try:
            source_stat = os.fstat(source_fd)
            if not stat.S_ISREG(source_stat.st_mode):
                raise ValueError("source_path must name one regular file")
            if source_stat.st_size > max_bytes:
                raise ValueError(f"File exceeds {max_bytes} byte promotion limit")
            with os.fdopen(source_fd, "rb", closefd=False) as source_file:
                content = source_file.read(max_bytes + 1)
        finally:
            os.close(source_fd)
        if len(content) > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte promotion limit")

        installed = self.write_bytes_atomic(
            target_root,
            target_relative,
            content,
            overwrite=overwrite,
            max_bytes=max_bytes,
        )
        return {
            "source_path": str(self._strict_relative_path(source_relative, label="source_path")),
            "target_path": installed["path"],
            "size_bytes": installed["size_bytes"],
            "sha256": installed["sha256"],
            "overwritten": installed["overwritten"],
        }

    async def promote_file_governed(
        self,
        source_root: Path,
        source_relative: str,
        target_root: Path,
        target_relative: str,
        *,
        overwrite: bool,
        workspace_id: str,
        authority: HookInvocationContext,
        max_bytes: int = MAX_PROMOTION_BYTES,
    ) -> dict[str, Any]:
        """Publish through the authoritative file boundary with enforceable Hooks."""

        if authority.workspace_id != workspace_id:
            raise PolicyDenied("artifact promotion is outside the Hook authority workspace")
        before = authority.model_copy(
            update={
                "payload": {
                    "operation": "promote_file",
                    "source_path": str(
                        self._strict_relative_path(source_relative, label="source_path")
                    ),
                    "target_path": str(
                        self._strict_relative_path(target_relative, label="target_path")
                    ),
                    "overwrite": overwrite,
                    "max_bytes": max_bytes,
                }
            }
        )
        await dispatch_before(
            self.hooks,
            LifecyclePoint.ARTIFACT_BEFORE_PROMOTE,
            before,
        )
        result = self.promote_file(
            source_root,
            source_relative,
            target_root,
            target_relative,
            overwrite=overwrite,
            max_bytes=max_bytes,
        )
        await dispatch_observer(
            self.hooks,
            LifecyclePoint.ARTIFACT_AFTER_PROMOTE,
            authority.model_copy(
                update={
                    "payload": {
                        "operation": "promote_file",
                        "size_bytes": int(result["size_bytes"]),
                        "sha256": str(result["sha256"]),
                        "overwritten": bool(result["overwritten"]),
                        "completed": True,
                    }
                }
            ),
        )
        return result

    def write_bytes_atomic(
        self,
        root: Path,
        relative: str,
        content: bytes,
        *,
        overwrite: bool,
        max_bytes: int = MAX_PROMOTION_BYTES,
    ) -> dict[str, Any]:
        """Atomically install bounded bytes below a symlink-free target path."""

        root = self.authorize_workspace_root(root)
        if len(content) > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte write limit")
        target = self._safe_target(root, relative)
        target_existed = target.exists()
        if target_existed:
            if not target.is_file():
                raise ValueError("target path must name a regular file")
            if not overwrite:
                raise FileExistsError(f"Workspace file {relative!r} already exists")

        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".promoting", dir=target.parent
        )
        temp = Path(temp_name)
        try:
            with os.fdopen(temp_fd, "wb") as target_file:
                target_file.write(content)
                target_file.flush()
                os.fsync(target_file.fileno())
            if overwrite:
                # ``replace`` is atomic when source and destination share a directory.
                os.replace(temp, target)
            else:
                try:
                    # A hard-link install fails atomically if another writer won.
                    os.link(temp, target, follow_symlinks=False)
                except FileExistsError:
                    raise FileExistsError(f"Workspace file {relative!r} already exists") from None
                temp.unlink()
        finally:
            if temp.exists():
                temp.unlink()

        return {
            "path": str(self._strict_relative_path(relative, label="target_path")),
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "overwritten": target_existed,
        }

    async def write_stream_atomic(
        self,
        root: Path,
        relative: str,
        chunks: AsyncIterable[bytes],
        *,
        overwrite: bool,
        max_bytes: int,
    ) -> dict[str, Any]:
        """Stream bounded bytes into a same-directory temp and atomically install it."""

        root = self.authorize_workspace_root(root)
        target = self._safe_target(root, relative)
        if target.exists():
            if not target.is_file():
                raise ValueError("target path must name a regular file")
            if not overwrite:
                raise FileExistsError(f"Workspace file {relative!r} already exists")

        temp_fd, temp_name = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".uploading", dir=target.parent
        )
        temp = Path(temp_name)
        size = 0
        digest = hashlib.sha256()
        try:
            with os.fdopen(temp_fd, "wb") as target_file:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise WorkspaceFileTooLarge(f"Upload exceeds the {max_bytes} byte limit")
                    target_file.write(chunk)
                    digest.update(chunk)
                target_file.flush()
                os.fsync(target_file.fileno())

            # Recheck after streaming: another writer must not be able to replace a
            # parent with a symlink while this request is receiving its body.
            target = self._safe_target(root, relative)
            target_existed = target.exists()
            if target_existed and not target.is_file():
                raise ValueError("target path must name a regular file")
            if overwrite:
                os.replace(temp, target)
            else:
                try:
                    os.link(temp, target, follow_symlinks=False)
                except FileExistsError:
                    raise FileExistsError(f"Workspace file {relative!r} already exists") from None
                temp.unlink()
        finally:
            if temp.exists():
                temp.unlink()

        return {
            "path": str(self._strict_relative_path(relative, label="target_path")),
            "size_bytes": size,
            "sha256": digest.hexdigest(),
            "overwritten": target_existed,
        }

    def open_regular_file(
        self,
        root: Path,
        relative: str,
        *,
        max_bytes: int | None = None,
    ) -> tuple[BinaryIO, int]:
        """Open one symlink-free regular file and return its stable descriptor and size."""

        root = self.authorize_workspace_root(root)
        path = self._regular_file_without_symlinks(root, relative, label="path")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise ValueError("path must name one regular file")
            if max_bytes is not None and metadata.st_size > max_bytes:
                raise ValueError(f"File exceeds {max_bytes} byte read limit")
            return os.fdopen(descriptor, "rb"), metadata.st_size
        except Exception:
            os.close(descriptor)
            raise
