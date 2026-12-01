"""Concrete, bounded handlers for trusted harness-owned tools.

This module is deliberately dependency-light.  Every filesystem operation is rooted
under the execution envelope's authorized workspace mount, and every authority-store
operation validates the envelope's workspace/run ownership before returning data.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import csv
import difflib
import hashlib
import html
import io
import json
import math
import mimetypes
import os
import posixpath
import re
import selectors
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import tarfile
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from punty.agents.factory import AgentFactory
from punty.agents.registry import AgentRegistry
from punty.artifacts.widgets import WIDGET_MEDIA_TYPE, validate_widget_manifest
from punty.domain import AgentMessageCreate, AgentState
from punty.errors import Conflict, PolicyDenied
from punty.events.models import Actor, AggregateRef, EventAppend
from punty.execution.models import ExecutionEnvelope, execution_job_projection
from punty.hooks.dispatch import dispatch_before, dispatch_observer
from punty.hooks.models import HookInvocationContext, LifecyclePoint
from punty.ids import event_causation_id
from punty.memory.store import MemoryStore
from punty.messaging.service import AgentMessageBus
from punty.scheduling.models import ScheduleCreate, ScheduleUpdate
from punty.store.base import SqlStore
from punty.store.executor import offload_in_transaction
from punty.time import iso_now
from punty.workspace.git import (
    hardened_git_argv,
    hardened_git_environment,
    require_git_repository,
)
from punty.workspace.manager import WorkspaceManager

if TYPE_CHECKING:
    from punty.scheduling.service import ScheduleService

MAX_TEXT_BYTES = 2_000_000
MAX_ARTIFACT_BYTES = 5_000_000
MAX_ARCHIVE_BYTES = 100_000_000
MAX_ARCHIVE_MEMBERS = 5_000
MAX_COPY_BYTES = 100_000_000
MAX_COPY_ENTRIES = 5_000
MAX_COMMAND_OUTPUT_BYTES = 4_000_000
MAX_COMMAND_STREAM_BYTES = 2_000_000
MAX_ZIP_DIRECTORY_BYTES = 4_000_000
EXCLUDED_PARTS = {".git", ".venv", "node_modules", "__pycache__", ".harness"}


NativeHandler = Callable[["NativeToolContext", dict[str, Any]], Any]

# A module-owned executor avoids both blocking the API loop and coupling native tool
# lifetime to asyncio's default executor (which is recreated/shut down by test and
# embedded event loops). The bounded pool also caps simultaneous parser/scan work.
_NATIVE_HANDLER_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="harness-native",
)


@dataclass(slots=True)
class NativeToolContext:
    envelope: ExecutionEnvelope
    root: Path
    store: SqlStore
    workspace: WorkspaceManager
    memory: MemoryStore
    registry: AgentRegistry
    factory: AgentFactory

    def result(self, value: Any) -> dict[str, Any]:
        return {"result": value}

    def tool_call_causation(self) -> str | None:
        """The ``evt_`` id of this tool call's ``tool.requested`` event.

        Events emitted because of a native tool call must link to that call's canonical
        event. ``toolcall_`` ids are aggregate ids and dangle when used as causation.
        """

        if self.envelope.run_id:
            event_id = self.factory.journal.latest_event_id(
                self.envelope.run_id,
                "tool.requested",
                aggregate_id=self.envelope.tool_call_id,
            )
            if event_id is not None:
                return event_id
        return event_causation_id(self.envelope.causation_id)

    def validate_authority(self) -> None:
        run = self.store.get_run(self.envelope.run_id)
        agent = self.store.get_agent_instance(self.envelope.agent_instance_id)
        if run.workspace_id != self.envelope.workspace_id:
            raise PolicyDenied("Tool workspace is outside the current run")
        if agent.run_id != run.id:
            raise PolicyDenied("Tool caller is outside the current run")
        if agent.workspace_path is None or Path(agent.workspace_path).resolve() != self.root:
            raise PolicyDenied("Tool workspace mount is not the caller's workspace")


@dataclass(slots=True)
class _ManagedProcess:
    id: str
    run_id: str
    workspace_id: str
    agent_instance_id: str
    argv: list[str]
    cwd: str
    process: asyncio.subprocess.Process
    stdout_path: Path
    stderr_path: Path
    stdout_file: Any
    stderr_file: Any
    started_at: str
    completed_at: str | None = None
    hook_exit_emitted: bool = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "argv": self.argv,
            "cwd": self.cwd,
            "pid": self.process.pid,
            "running": self.process.returncode is None,
            "return_code": self.process.returncode,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


class _PlainTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data.strip():
            self.parts.append(data)

    def text(self) -> str:
        return "\n".join(self.parts)


class NativeToolDispatcher:
    """Name-to-handler dispatcher shared by every in-process native invocation."""

    PROCESS_ALLOWED = {
        "python",
        "python3",
        "pytest",
        "git",
        "ls",
        "find",
        "cat",
        "sed",
        "grep",
        "rg",
        "pwd",
        "true",
        "false",
        "echo",
        "make",
        "npm",
        "node",
        "ruff",
        "mypy",
        "uv",
        "cargo",
        "go",
    }
    CONTAINER_REFERENCE = re.compile(
        r"[A-Za-z0-9][A-Za-z0-9._/-]{0,220}(?::[A-Za-z0-9_.-]{1,128})?\Z"
    )
    CONTAINER_TRANSPORT_PREFIXES = (
        "containers-storage:",
        "docker:",
        "docker-archive:",
        "dir:",
        "oci:",
        "oci-archive:",
    )

    def __init__(
        self,
        store: SqlStore,
        workspace: WorkspaceManager,
        memory: MemoryStore,
        registry: AgentRegistry,
        factory: AgentFactory,
        *,
        allow_development_host_execution: bool = False,
        allow_container_control: bool = False,
    ) -> None:
        self.store = store
        self.workspace = workspace
        self.memory = memory
        self.registry = registry
        self.factory = factory
        self.allow_development_host_execution = allow_development_host_execution
        self.allow_container_control = allow_container_control
        self.podman_binary = shutil.which("podman")
        self.schedule_service: ScheduleService | None = None
        self.processes: dict[str, _ManagedProcess] = {}
        self._process_watchers: set[asyncio.Task[None]] = set()
        self.handlers: dict[str, NativeHandler] = {
            "workspace.stat": self.workspace_stat,
            "workspace.search": self.workspace_search,
            "workspace.patch": self.workspace_patch,
            "workspace.mkdir": self.workspace_mkdir,
            "workspace.move": self.workspace_move,
            "workspace.copy": self.workspace_copy,
            "workspace.trash": self.workspace_trash,
            "archive.inspect": self.archive_inspect,
            "archive.create": self.archive_create,
            "archive.extract": self.archive_extract,
            "artifact.list": self.artifact_list,
            "artifact.read": self.artifact_read,
            "artifact.create": self.artifact_create,
            "artifact.update": self.artifact_update,
            "artifact.compare": self.artifact_compare,
            "artifact.export": self.artifact_export,
            "widget.create": self.widget_create,
            "widget.update": self.widget_update,
            "memory.list": self.memory_list,
            "memory.create": self.memory_create,
            "memory.update": self.memory_update,
            "memory.delete": self.memory_delete,
            "context.inspect": self.context_inspect,
            "context.search": self.context_search,
            "context.add_source": self.context_add_source,
            "conversation.search": self.conversation_search,
            "conversation.read": self.conversation_read,
            "run.inspect": self.run_inspect,
            "team.status": self.team_status,
            "execution.inspect": self.execution_inspect,
            "schedule.inspect": self.schedule_inspect,
            "schedule.manage": self.schedule_manage,
            "agent.inspect": self.agent_inspect,
            "agent.message": self.agent_message,
            "agent.wait": self.agent_wait,
            "agent.cancel": self.agent_cancel,
            "code.search": self.code_search,
            "code.symbols": self.code_symbols,
            "code.references": self.code_references,
            "code.diagnostics": self.code_diagnostics,
            "git.status": self.git_status,
            "git.log": self.git_log,
            "git.show": self.git_show,
            "git.blame": self.git_blame,
            "git.branches": self.git_branches,
            "git.stage": self.git_stage,
            "git.commit": self.git_commit,
            "git.diff": self.git_diff,
            "process.start": self.process_start,
            "process.status": self.process_status,
            "process.logs": self.process_logs,
            "process.input": self.process_input,
            "process.stop": self.process_stop,
            "test.discover": self.test_discover,
            "quality.run": self.quality_run,
            "document.extract": self.document_extract,
            "document.compare": self.document_compare,
            "document.compose": self.document_compose,
            "spreadsheet.query": self.spreadsheet_query,
            "spreadsheet.transform": self.spreadsheet_transform,
            "spreadsheet.edit": self.spreadsheet_edit,
            "data.profile": self.data_profile,
            "data.query": self.data_query,
            "data.transform": self.data_transform,
            "chart.render": self.chart_render,
            "corpus.index": self.corpus_index,
            "corpus.search": self.corpus_search,
            "experiment.run": self.experiment_run,
            "experiment.compare": self.experiment_compare,
            "secrets.list_refs": self.secrets_list_refs,
            "container.inspect": self.container_inspect,
            "container.build": self.container_build,
            "container.test": self.container_test,
        }

    def bind_schedule_service(self, service: ScheduleService) -> None:
        """Bind the single validated scheduling service after app construction.

        Native handlers are built before ``ControlService``/``ScheduleService`` to
        avoid a dependency cycle.  Until this explicit binding occurs every schedule
        mutation fails as unavailable instead of implementing a second scheduler.
        """

        self.schedule_service = service

    def _require_development_host_execution(self, tool_name: str) -> None:
        if not self.allow_development_host_execution:
            raise PolicyDenied(
                f"{tool_name} is a degraded development-only host adapter and is "
                "disabled unless PUNTY_UNSAFE_LOCAL_TOOL_EXECUTION is explicitly enabled; "
                "use the Podman sandbox tool path for model-authored code"
            )

    def _require_container_control(self) -> str:
        if not self.allow_container_control:
            raise PolicyDenied(
                "container tools are unavailable until the validated Podman backend is enabled"
            )
        if self.podman_binary is None:
            raise RuntimeError("podman is unavailable on the API host")
        return self.podman_binary

    async def dispatch(self, envelope: ExecutionEnvelope) -> dict[str, Any]:
        try:
            handler = self.handlers[envelope.tool_name]
        except KeyError as exc:
            raise ValueError(
                f"native tool {envelope.tool_name!r} has no registered handler"
            ) from exc
        context = NativeToolContext(
            envelope=envelope,
            root=Path(envelope.workspace_mount.source).resolve(),
            store=self.store,
            workspace=self.workspace,
            memory=self.memory,
            registry=self.registry,
            factory=self.factory,
        )
        context.validate_authority()
        if asyncio.iscoroutinefunction(handler):
            resolved = await handler(context, envelope.arguments)
        else:
            # Filesystem parsers and repository inspection are bounded below, but
            # they are still synchronous stdlib/system adapters. Never block the API
            # event loop while they operate on operator-controlled bytes.
            future = _NATIVE_HANDLER_EXECUTOR.submit(handler, context, envelope.arguments)
            while not future.done():
                await asyncio.sleep(0.005)
            value = future.result()
            resolved = await value if isinstance(value, Awaitable) else value
        if not isinstance(resolved, dict) or not all(isinstance(key, str) for key in resolved):
            raise TypeError("native handlers must return a string-keyed object")
        return {str(key): item for key, item in resolved.items()}

    def registered_names(self) -> set[str]:
        return set(self.handlers)

    def health(self) -> dict[str, Any]:
        optional = [
            "git",
            "rg",
            "pandoc",
            "pdftotext",
            "pdfinfo",
            "tesseract",
            "libreoffice",
            "ffmpeg",
            "ffprobe",
            "podman",
        ]
        return {
            "handler_count": len(self.handlers),
            "handlers": sorted(self.handlers),
            "adapters": {
                name: {"healthy": shutil.which(name) is not None, "path": shutil.which(name)}
                for name in optional
            },
            "development_host_execution": self.allow_development_host_execution,
            "managed_process_hooks": {
                "configured": self.workspace.hooks is not None,
                "owner": "NativeToolDispatcher.process_start",
                "pending_exit_watchers": len(self._process_watchers),
            },
            "container_control": {
                "enabled": self.allow_container_control,
                "healthy": self.allow_container_control and self.podman_binary is not None,
            },
        }

    # Filesystem helpers -----------------------------------------------------
    @staticmethod
    def _relative(relative: str) -> Path:
        path = Path(relative)
        if relative == ".":
            return path
        if path.is_absolute() or not path.parts or any(part in {"", ".."} for part in path.parts):
            raise PolicyDenied("path must be relative and may not contain '..'")
        return path

    @classmethod
    def _safe_path(
        cls,
        root: Path,
        relative: str,
        *,
        allow_missing: bool = False,
        allow_symlink_leaf: bool = False,
    ) -> Path:
        rel = cls._relative(relative)
        current = root.resolve()
        for index, part in enumerate(rel.parts):
            current = current / part
            last = index == len(rel.parts) - 1
            if current.is_symlink() and not (last and allow_symlink_leaf):
                raise PolicyDenied("workspace paths may not traverse symbolic links")
            if not current.exists() and not (allow_missing or last):
                raise FileNotFoundError(str(rel))
        candidate = WorkspaceManager.resolve_under(root, rel)
        if not allow_missing and not candidate.exists() and not candidate.is_symlink():
            raise FileNotFoundError(str(rel))
        return candidate

    @classmethod
    def _regular_file(cls, root: Path, relative: str, max_bytes: int = MAX_TEXT_BYTES) -> Path:
        path = cls._safe_path(root, relative)
        mode = path.stat(follow_symlinks=False).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"{relative!r} is not a regular file")
        if path.stat().st_size > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte limit")
        return path

    @staticmethod
    def _digest(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(131_072), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def _ensure_parent(cls, root: Path, relative: str) -> Path:
        rel = cls._relative(relative)
        parent = rel.parent
        current = root.resolve()
        for part in parent.parts:
            if part == ".":
                continue
            current = current / part
            if current.is_symlink():
                raise PolicyDenied("workspace paths may not traverse symbolic links")
            if current.exists() and not current.is_dir():
                raise NotADirectoryError(str(current))
            current.mkdir(exist_ok=True)
        return WorkspaceManager.resolve_under(root, rel)

    @staticmethod
    def _bounded_text(path: Path, max_bytes: int = MAX_TEXT_BYTES) -> str:
        if path.stat().st_size > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} byte limit")
        return path.read_text(encoding="utf-8")

    @staticmethod
    def _run_bounded_process(
        argv: Sequence[str],
        *,
        cwd: Path,
        environment: Mapping[str, str],
        timeout: int,
    ) -> dict[str, Any]:
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(environment),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert process.stdout is not None and process.stderr is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        total_output = 0
        output_limited = False
        deadline = time.monotonic() + timeout

        def terminate() -> None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                with contextlib.suppress(ProcessLookupError):
                    process.kill()

        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    terminate()
                    process.wait(timeout=2)
                    raise subprocess.TimeoutExpired(list(argv), timeout)
                for key, _ in selector.select(timeout=min(0.1, remaining)):
                    chunk = os.read(key.fd, 65_536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    total_output += len(chunk)
                    buffer = buffers[str(key.data)]
                    capacity = MAX_COMMAND_STREAM_BYTES - len(buffer)
                    if capacity > 0:
                        buffer.extend(chunk[:capacity])
                    if total_output > MAX_COMMAND_OUTPUT_BYTES and not output_limited:
                        output_limited = True
                        terminate()
            return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
        finally:
            selector.close()
            process.stdout.close()
            process.stderr.close()
        stderr = buffers["stderr"].decode("utf-8", errors="replace")
        if output_limited:
            return_code = 125
            stderr = (stderr + "\nprocess output exceeded the 4 MB safety limit").strip()
        return {
            "argv": list(argv),
            "exit_code": return_code,
            "stdout": buffers["stdout"].decode("utf-8", errors="replace"),
            "stderr": stderr,
            "output_limited": output_limited,
        }

    @classmethod
    def _run_command(
        cls,
        argv: Sequence[str],
        root: Path,
        *,
        timeout: int = 30,
        cwd: Path | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        if extra_env is not None:
            environment.update(extra_env)
        return cls._run_bounded_process(
            argv,
            cwd=cwd or root,
            environment=environment,
            timeout=timeout,
        )

    @classmethod
    def _iter_workspace_files(
        cls,
        base: Path,
        *,
        max_entries: int,
        excluded_parts: set[str] | None = None,
    ) -> Iterable[Path]:
        if base.is_symlink():
            raise PolicyDenied("workspace traversal refuses symbolic links")
        if base.is_file():
            yield base
            return
        stack = [base]
        entries = 0
        while stack:
            directory = stack.pop()
            with os.scandir(directory) as iterator:
                for item in iterator:
                    entries += 1
                    if entries > max_entries:
                        raise ValueError(f"workspace traversal exceeds {max_entries} entries")
                    metadata = item.stat(follow_symlinks=False)
                    path = Path(item.path)
                    if stat.S_ISLNK(metadata.st_mode):
                        continue
                    if stat.S_ISDIR(metadata.st_mode):
                        if excluded_parts is None or item.name not in excluded_parts:
                            stack.append(path)
                    elif stat.S_ISREG(metadata.st_mode):
                        yield path

    @classmethod
    def _bounded_regular_files(
        cls,
        source: Path,
        *,
        max_entries: int = MAX_COPY_ENTRIES,
        max_bytes: int = MAX_COPY_BYTES,
    ) -> tuple[list[Path], int, int]:
        if source.is_symlink():
            raise PolicyDenied("symbolic links are refused")
        if source.is_file():
            size = source.stat().st_size
            if size > max_bytes:
                raise ValueError(f"operation exceeds {max_bytes} byte limit")
            return [source], size, 1
        if not source.is_dir():
            raise ValueError("source must be a regular file or directory")
        files: list[Path] = []
        total = 0
        entries = 0
        stack = [source]
        while stack:
            directory = stack.pop()
            with os.scandir(directory) as iterator:
                for item in iterator:
                    entries += 1
                    if entries > max_entries:
                        raise ValueError(f"operation exceeds {max_entries} entry limit")
                    metadata = item.stat(follow_symlinks=False)
                    path = Path(item.path)
                    if stat.S_ISLNK(metadata.st_mode):
                        raise PolicyDenied("symbolic links are refused")
                    if stat.S_ISDIR(metadata.st_mode):
                        stack.append(path)
                        continue
                    if not stat.S_ISREG(metadata.st_mode):
                        raise PolicyDenied("special filesystem entries are refused")
                    total += metadata.st_size
                    if total > max_bytes:
                        raise ValueError(f"operation exceeds {max_bytes} byte limit")
                    files.append(path)
        return files, total, entries

    @staticmethod
    def _zip_preflight(path: Path) -> tuple[int, int]:
        """Bound ZIP central-directory allocation before ``zipfile`` parses it."""

        size = path.stat().st_size
        with path.open("rb") as stream:
            stream.seek(max(0, size - (65_535 + 22)))
            trailer = stream.read(65_535 + 22)
        offset = trailer.rfind(b"PK\x05\x06")
        if offset < 0 or len(trailer) - offset < 22:
            raise ValueError("ZIP end-of-central-directory record is missing")
        (
            _signature,
            disk,
            directory_disk,
            disk_entries,
            total_entries,
            directory_size,
            directory_offset,
            comment_size,
        ) = struct.unpack_from("<4s4H2LH", trailer, offset)
        if offset + 22 + comment_size > len(trailer):
            raise ValueError("ZIP end-of-central-directory record is truncated")
        if disk or directory_disk or disk_entries != total_entries:
            raise ValueError("multi-disk ZIP archives are unsupported")
        if total_entries == 0xFFFF or directory_size == 0xFFFFFFFF:
            raise ValueError("ZIP64 archives are unsupported by the in-process adapter")
        if total_entries > MAX_ARCHIVE_MEMBERS:
            raise ValueError("archive member limit exceeded")
        if directory_size > MAX_ZIP_DIRECTORY_BYTES:
            raise ValueError("ZIP central directory exceeds the 4 MB safety limit")
        if directory_offset + directory_size > size:
            raise ValueError("ZIP central directory is outside the archive")
        return total_entries, directory_size

    @staticmethod
    def _libreoffice_argv(profile: Path, *arguments: str) -> list[str]:
        """Return the fixed, macro-resistant host LibreOffice prefix.

        This remains a host parser (and is surfaced as degraded in tool metadata),
        but it never inherits an operator profile, extension set, or recovery state.
        """

        profile.mkdir(parents=True, exist_ok=True)
        return [
            "libreoffice",
            f"-env:UserInstallation={profile.resolve().as_uri()}",
            "--headless",
            "--safe-mode",
            "--norestore",
            "--nodefault",
            "--nolockcheck",
            "--nofirststartwizard",
            "--nologo",
            "--invisible",
            *arguments,
        ]

    # Workspace --------------------------------------------------------------
    def workspace_stat(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        relative = str(args["path"])
        path = self._safe_path(context.root, relative, allow_symlink_leaf=True)
        metadata = path.lstat()
        kind = (
            "symlink"
            if stat.S_ISLNK(metadata.st_mode)
            else "directory"
            if stat.S_ISDIR(metadata.st_mode)
            else "file"
        )
        value: dict[str, Any] = {
            "path": str(self._relative(relative)),
            "kind": kind,
            "size_bytes": 0 if kind == "directory" else metadata.st_size,
            "modified_ns": metadata.st_mtime_ns,
            "mode": stat.filemode(metadata.st_mode),
        }
        if kind == "file" and metadata.st_size <= MAX_COPY_BYTES:
            value["sha256"] = self._digest(path)
        return context.result(value)

    def workspace_search(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        base = self._safe_path(context.root, str(args.get("path", ".")))
        query = str(args["query"])
        regex = bool(args.get("regex", False))
        case_sensitive = bool(args.get("case_sensitive", False))
        limit = int(args.get("limit", 100))
        if regex:
            if shutil.which("rg") is None:
                raise RuntimeError("regex search requires the non-backtracking ripgrep engine")
            target = str(base.relative_to(context.root)) or "."
            argv = [
                "rg",
                "--json",
                "--no-config",
                "--no-messages",
                "--color=never",
                "--max-filesize=2M",
                f"--max-count={limit}",
                "--glob",
                str(args.get("glob", "*")),
                "--glob",
                "!.git/**",
                "--glob",
                "!.venv/**",
                "--glob",
                "!node_modules/**",
            ]
            if not case_sensitive:
                argv.append("--ignore-case")
            argv.extend(["--regexp", query, "--", target])
            result = self._run_command(argv, context.root, timeout=15)
            if result["exit_code"] not in {0, 1}:
                raise ValueError(str(result["stderr"] or "invalid regular expression"))
            regex_matches: list[dict[str, Any]] = []
            scanned_paths: set[str] = set()
            for record in str(result["stdout"]).splitlines():
                try:
                    payload = json.loads(record)
                except json.JSONDecodeError:
                    continue
                if payload.get("type") != "match" or not isinstance(payload.get("data"), dict):
                    continue
                data = payload["data"]
                raw_path = data.get("path", {}).get("text")
                line_text = data.get("lines", {}).get("text")
                line_number = data.get("line_number")
                if not isinstance(raw_path, str) or not isinstance(line_text, str):
                    continue
                scanned_paths.add(raw_path)
                regex_matches.append(
                    {
                        "path": raw_path,
                        "line": int(line_number or 0),
                        "text": line_text.rstrip("\r\n")[:2_000],
                    }
                )
                if len(regex_matches) >= limit:
                    break
            return context.result(
                {
                    "matches": regex_matches,
                    "scanned_files": len(scanned_paths),
                    "truncated": len(regex_matches) >= limit,
                    "regex_engine": "ripgrep-linear-time",
                }
            )
        needle = query if case_sensitive else query.casefold()
        glob_pattern = str(args.get("glob", "*"))
        matches: list[dict[str, Any]] = []
        scanned = 0
        candidates = self._iter_workspace_files(
            base,
            max_entries=20_000,
            excluded_parts=EXCLUDED_PARTS,
        )
        for path in candidates:
            if len(matches) >= limit or scanned >= 2_000:
                break
            if not path.relative_to(base if base.is_dir() else context.root).match(
                glob_pattern
            ) or any(part in EXCLUDED_PARTS for part in path.relative_to(context.root).parts):
                continue
            scanned += 1
            if path.stat().st_size > MAX_TEXT_BYTES:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                found = needle in (line if case_sensitive else line.casefold())
                if found:
                    matches.append(
                        {
                            "path": str(path.relative_to(context.root)),
                            "line": number,
                            "text": line[:2_000],
                        }
                    )
                    if len(matches) >= limit:
                        break
        return context.result(
            {"matches": matches, "scanned_files": scanned, "truncated": len(matches) >= limit}
        )

    def workspace_patch(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        relative = str(args["path"])
        path = self._regular_file(context.root, relative)
        before = path.read_bytes()
        before_hash = hashlib.sha256(before).hexdigest()
        expected = args.get("expected_sha256")
        if expected is not None and str(expected) != before_hash:
            raise ValueError(f"File digest is {before_hash}; expected {expected}")
        text = before.decode("utf-8")
        if "unified_diff" in args:
            text, hunk_count = self._apply_unified_diff(
                text,
                str(args["unified_diff"]),
                relative,
            )
            counts: list[int] = []
        else:
            hunk_count = 0
            counts = []
            for edit in args["replacements"]:
                old = str(edit["old"])
                if not old:
                    raise ValueError("replacement old text may not be empty")
                requested = int(edit.get("count", 1))
                available = text.count(old)
                if available < requested:
                    raise ValueError(
                        f"replacement expected {requested} occurrence(s), found {available}"
                    )
                text = text.replace(old, str(edit["new"]), requested)
                counts.append(requested)
        installed = context.workspace.write_bytes_atomic(
            context.root, relative, text.encode(), overwrite=True, max_bytes=MAX_TEXT_BYTES
        )
        return context.result(
            {
                **installed,
                "previous_sha256": before_hash,
                "replacement_counts": counts,
                "hunks_applied": hunk_count,
            }
        )

    @classmethod
    def _apply_unified_diff(cls, original: str, patch: str, relative: str) -> tuple[str, int]:
        """Apply strict, single-file unified-diff hunks without invoking host Git.

        File creation/deletion/rename are intentionally handled by the dedicated
        workspace write/trash/move tools. This parser accepts ordinary ``---``/``+++``
        headers but requires them to identify the explicitly authorized ``path``.
        """

        if len(patch.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError(f"patch exceeds {MAX_TEXT_BYTES} byte limit")
        lines = patch.splitlines(keepends=True)
        cursor = 0

        def header_path(line: str, marker: str) -> str:
            value = line.removeprefix(marker).rstrip("\r\n").split("\t", 1)[0]
            if value in {"/dev/null", "dev/null"}:
                raise ValueError("workspace.patch does not create or delete files")
            if value.startswith(("a/", "b/")):
                value = value[2:]
            cls._relative(value)
            if value != relative:
                raise PolicyDenied("unified-diff header does not match the authorized path")
            return value

        if lines and lines[0].startswith("--- "):
            if len(lines) < 2 or not lines[1].startswith("+++ "):
                raise ValueError("unified diff is missing its +++ file header")
            header_path(lines[0], "--- ")
            header_path(lines[1], "+++ ")
            cursor = 2

        source = original.splitlines(keepends=True)
        output: list[str] = []
        source_cursor = 0
        hunk_count = 0
        hunk_header = re.compile(
            r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:[^\r\n]*)?(?:\r?\n)?$"
        )

        while cursor < len(lines):
            matched = hunk_header.fullmatch(lines[cursor])
            if matched is None:
                raise ValueError(f"invalid unified-diff hunk header at patch line {cursor + 1}")
            hunk_count += 1
            if hunk_count > 100:
                raise ValueError("patch exceeds the 100 hunk limit")
            old_start = int(matched.group(1))
            old_count = int(matched.group(2) or "1")
            new_start = int(matched.group(3))
            new_count = int(matched.group(4) or "1")
            source_target = 0 if old_start == 0 else old_start - 1
            output_target = 0 if new_start == 0 else new_start - 1
            if source_target < source_cursor or source_target > len(source):
                raise ValueError("unified-diff hunks overlap or point outside the source file")
            output.extend(source[source_cursor:source_target])
            source_cursor = source_target
            if len(output) != output_target:
                raise ValueError("unified-diff new-file line numbers are inconsistent")
            cursor += 1
            old_seen = 0
            new_seen = 0

            while cursor < len(lines) and not lines[cursor].startswith("@@ "):
                line = lines[cursor]
                if not line or line[0] not in {" ", "+", "-"}:
                    raise ValueError(f"invalid unified-diff body at patch line {cursor + 1}")
                marker = line[0]
                content = line[1:]
                cursor += 1
                if cursor < len(lines) and lines[cursor].rstrip("\r\n") == (
                    "\\ No newline at end of file"
                ):
                    content = content.removesuffix("\r\n").removesuffix("\n")
                    cursor += 1
                if marker in {" ", "-"}:
                    if source_cursor >= len(source) or source[source_cursor] != content:
                        raise ValueError(
                            f"unified-diff context mismatch near source line {source_cursor + 1}"
                        )
                    source_cursor += 1
                    old_seen += 1
                if marker in {" ", "+"}:
                    output.append(content)
                    new_seen += 1
            if old_seen != old_count or new_seen != new_count:
                raise ValueError("unified-diff hunk line counts do not match the declared header")

        if hunk_count == 0:
            raise ValueError("unified diff contains no hunks")
        output.extend(source[source_cursor:])
        result = "".join(output)
        if len(result.encode("utf-8")) > MAX_TEXT_BYTES:
            raise ValueError(f"patched file exceeds {MAX_TEXT_BYTES} byte limit")
        return result, hunk_count

    def workspace_mkdir(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        relative = str(args["path"])
        target = self._ensure_parent(context.root, relative)
        existed = target.exists()
        if existed and not target.is_dir():
            raise FileExistsError(relative)
        if existed and not bool(args.get("exist_ok", False)):
            raise FileExistsError(relative)
        target.mkdir(exist_ok=True)
        return context.result(
            {"path": str(target.relative_to(context.root)), "created": not existed}
        )

    def workspace_move(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        source = self._safe_path(context.root, str(args["source_path"]))
        target = self._ensure_parent(context.root, str(args["target_path"]))
        if target.exists() or target.is_symlink():
            if not bool(args["overwrite"]):
                raise FileExistsError(str(args["target_path"]))
            if target.is_dir() and any(target.iterdir()):
                raise ValueError("Refusing to overwrite a non-empty directory")
            if target.is_dir():
                target.rmdir()
            else:
                target.unlink()
        source.replace(target)
        return context.result(
            {
                "source_path": str(args["source_path"]),
                "target_path": str(args["target_path"]),
                "moved": True,
            }
        )

    def workspace_copy(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        source = self._safe_path(context.root, str(args["source_path"]))
        target = self._ensure_parent(context.root, str(args["target_path"]))
        if source.is_symlink():
            raise PolicyDenied("symbolic links cannot be copied")
        if target.exists() and not bool(args["overwrite"]):
            raise FileExistsError(str(args["target_path"]))
        entries, size, _ = self._bounded_regular_files(source)
        if source.is_file():
            context.workspace.write_bytes_atomic(
                context.root,
                str(args["target_path"]),
                source.read_bytes(),
                overwrite=bool(args["overwrite"]),
                max_bytes=MAX_COPY_BYTES,
            )
        else:
            if target.exists() and bool(args["overwrite"]) and not target.is_dir():
                raise ValueError("directory copy target is not a directory")
            target.mkdir(parents=True, exist_ok=True)
            for item in entries:
                destination = target / item.relative_to(source)
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists() and not bool(args["overwrite"]):
                    raise FileExistsError(str(destination.relative_to(context.root)))
                destination.write_bytes(item.read_bytes())
        return context.result(
            {
                "source_path": str(args["source_path"]),
                "target_path": str(args["target_path"]),
                "entries": len(entries),
                "size_bytes": size,
            }
        )

    def workspace_trash(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        source = self._safe_path(context.root, str(args["path"]))
        if source == context.root:
            raise PolicyDenied("workspace root cannot be trashed")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        digest = hashlib.sha256(str(source.relative_to(context.root)).encode()).hexdigest()[:10]
        trash_relative = f".harness/trash/{stamp}-{digest}-{source.name}"
        target = self._ensure_parent(context.root, trash_relative)
        source.replace(target)
        return context.result(
            {"path": str(args["path"]), "trash_path": trash_relative, "recoverable": True}
        )

    # Archives ---------------------------------------------------------------
    def archive_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        path = self._regular_file(context.root, str(args["path"]), MAX_ARCHIVE_BYTES)
        limit = int(args.get("limit", 100))
        members: list[dict[str, Any]] = []
        archive_format: str
        if zipfile.is_zipfile(path):
            archive_format = "zip"
            expected_total, _ = self._zip_preflight(path)
            with zipfile.ZipFile(path) as archive:
                infos = archive.infolist()
                if len(infos) != expected_total:
                    raise ValueError("ZIP central-directory member count changed during parsing")
                expanded = 0
                for item in infos:
                    expanded += max(0, item.file_size)
                    if expanded > MAX_ARCHIVE_BYTES:
                        raise ValueError("archive expanded-size limit exceeded")
                for item in infos[:limit]:
                    members.append(
                        {
                            "name": item.filename,
                            "size_bytes": item.file_size,
                            "compressed_bytes": item.compress_size,
                            "kind": "directory" if item.is_dir() else "file",
                        }
                    )
                total = len(infos)
        elif tarfile.is_tarfile(path):
            archive_format = "tar"
            with tarfile.open(path) as archive:
                total = 0
                expanded = 0
                for tar_item in archive:
                    total += 1
                    expanded += max(0, tar_item.size)
                    if total > MAX_ARCHIVE_MEMBERS:
                        raise ValueError("archive member limit exceeded")
                    if expanded > MAX_ARCHIVE_BYTES:
                        raise ValueError("archive expanded-size limit exceeded")
                    if total <= limit:
                        members.append(
                            {
                                "name": tar_item.name,
                                "size_bytes": tar_item.size,
                                "kind": "directory"
                                if tar_item.isdir()
                                else "file"
                                if tar_item.isfile()
                                else "link_or_special",
                            }
                        )
        else:
            raise ValueError("unsupported archive; expected ZIP or TAR")
        return context.result(
            {
                "path": str(args["path"]),
                "format": archive_format,
                "members": members,
                "member_count": total,
                "truncated": total > limit,
            }
        )

    def archive_create(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        target_relative = str(args["target_path"])
        target = self._ensure_parent(context.root, target_relative)
        if target.exists() and not bool(args["overwrite"]):
            raise FileExistsError(target_relative)
        sources = [
            (self._safe_path(context.root, str(item)), self._relative(str(item)))
            for item in args["paths"]
        ]
        archive_items: list[tuple[Path, Path]] = []
        total_entries = 0
        total_bytes = 0
        for source, relative in sources:
            files, size, entries = self._bounded_regular_files(source)
            total_entries += entries
            total_bytes += size
            if total_entries > MAX_ARCHIVE_MEMBERS:
                raise ValueError("archive member limit exceeded")
            if total_bytes > MAX_ARCHIVE_BYTES:
                raise ValueError("archive input exceeds expanded-size limit")
            for item in files:
                if item != target:
                    archive_items.append(
                        (
                            item,
                            relative if source.is_file() else relative / item.relative_to(source),
                        )
                    )
        with tempfile.TemporaryDirectory(prefix="harness-archive-") as temp_dir:
            temp = Path(temp_dir) / (
                "archive.zip" if str(args["format"]) == "zip" else "archive.tar.gz"
            )
            if str(args["format"]) == "zip":
                with zipfile.ZipFile(temp, "w", zipfile.ZIP_DEFLATED) as archive:
                    for item, relative in archive_items:
                        archive.write(item, str(relative))
            else:
                with tarfile.open(temp, "w:gz") as archive:
                    for item, relative in archive_items:
                        archive.add(item, arcname=str(relative), recursive=False)
            content = temp.read_bytes()
            if len(content) > MAX_ARCHIVE_BYTES:
                raise ValueError(f"archive exceeds {MAX_ARCHIVE_BYTES} byte limit")
            installed = context.workspace.write_bytes_atomic(
                context.root,
                target_relative,
                content,
                overwrite=bool(args["overwrite"]),
                max_bytes=MAX_ARCHIVE_BYTES,
            )
        return context.result(
            {
                "path": target_relative,
                "format": str(args["format"]),
                "size_bytes": installed["size_bytes"],
                "sha256": installed["sha256"],
            }
        )

    def archive_extract(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        source = self._regular_file(context.root, str(args["path"]), MAX_ARCHIVE_BYTES)
        target_relative = str(args["target_path"])
        target = self._ensure_parent(context.root, target_relative)
        target.mkdir(exist_ok=True)
        overwrite = bool(args["overwrite"])
        files: list[tuple[str, bytes]] = []
        directories: set[str] = set()
        if zipfile.is_zipfile(source):
            expected_total, _ = self._zip_preflight(source)
            with zipfile.ZipFile(source) as archive:
                infos = archive.infolist()
                if len(infos) != expected_total:
                    raise ValueError("ZIP central-directory member count changed during parsing")
                total = sum(item.file_size for item in infos)
                if total > MAX_ARCHIVE_BYTES:
                    raise ValueError("archive expanded-size limit exceeded")
                for item in infos:
                    rel = self._relative(item.filename)
                    if item.is_dir():
                        directories.add(str(rel))
                    else:
                        files.append((str(rel), archive.read(item)))
        elif tarfile.is_tarfile(source):
            with tarfile.open(source) as archive:
                expanded_size = 0
                for member_count, tar_item in enumerate(archive, 1):
                    expanded_size += max(0, tar_item.size)
                    if member_count > MAX_ARCHIVE_MEMBERS:
                        raise ValueError("archive member limit exceeded")
                    if expanded_size > MAX_ARCHIVE_BYTES:
                        raise ValueError("archive expanded-size limit exceeded")
                    rel = self._relative(tar_item.name)
                    if tar_item.issym() or tar_item.islnk() or tar_item.isdev():
                        raise PolicyDenied("archive links and special files are refused")
                    if tar_item.isdir():
                        directories.add(str(rel))
                    elif tar_item.isfile():
                        stream = archive.extractfile(tar_item)
                        if stream is None:
                            raise ValueError(f"cannot read archive member {tar_item.name!r}")
                        files.append((str(rel), stream.read(MAX_ARCHIVE_BYTES + 1)))
        else:
            raise ValueError("unsupported archive; expected ZIP or TAR")
        if not overwrite:
            conflicts = [
                str(Path(target_relative) / name)
                for name, _ in files
                if self._safe_path(
                    context.root,
                    str(Path(target_relative) / name),
                    allow_missing=True,
                ).exists()
            ]
            if conflicts:
                raise FileExistsError(f"archive targets already exist: {', '.join(conflicts[:10])}")
        for directory in sorted(directories):
            destination = self._ensure_parent(context.root, str(Path(target_relative) / directory))
            if destination.is_symlink():
                raise PolicyDenied("archive target may not traverse symbolic links")
            destination.mkdir(exist_ok=True)
        written: list[str] = []
        for name, content in files:
            destination_relative = str(Path(target_relative) / name)
            context.workspace.write_bytes_atomic(
                context.root,
                destination_relative,
                content,
                overwrite=overwrite,
                max_bytes=MAX_ARCHIVE_BYTES,
            )
            written.append(destination_relative)
        return context.result(
            {
                "target_path": target_relative,
                "files": written,
                "file_count": len(written),
                "size_bytes": sum(len(content) for _, content in files),
            }
        )

    # Artifacts --------------------------------------------------------------
    @staticmethod
    def _artifact_owned(context: NativeToolContext, artifact_id: str) -> Any:
        artifact = context.store.get_artifact(artifact_id)
        if artifact.workspace_id != context.envelope.workspace_id:
            raise PolicyDenied("artifact is outside the active workspace")
        return artifact

    @staticmethod
    def _artifact_bytes(artifact: Any, max_bytes: int = MAX_ARTIFACT_BYTES) -> bytes:
        if int(artifact.size_bytes) > max_bytes:
            raise ValueError(f"Artifact exceeds {max_bytes} byte limit")
        path = Path(str(artifact.storage_path))
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"artifact content {artifact.id!r} is unavailable")
        content = path.read_bytes()
        if len(content) > max_bytes or hashlib.sha256(content).hexdigest() != artifact.sha256:
            raise ValueError("artifact content failed size or digest validation")
        return content

    def _put_artifact(
        self,
        context: NativeToolContext,
        *,
        name: str,
        media_type: str,
        content: bytes,
        metadata: dict[str, Any],
    ) -> Any:
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ValueError(f"Artifact exceeds {MAX_ARTIFACT_BYTES} byte limit")
        digest = hashlib.sha256(content).hexdigest()
        relative = f".harness/artifacts/content/{digest[:2]}/{digest}"
        installed = context.workspace.write_bytes_atomic(
            context.root,
            relative,
            content,
            overwrite=True,
            max_bytes=MAX_ARTIFACT_BYTES,
        )
        artifact = context.store.create_artifact_record(
            workspace_id=context.envelope.workspace_id,
            run_id=context.envelope.run_id,
            name=name,
            media_type=media_type,
            sha256=digest,
            size_bytes=len(content),
            storage_path=str(context.root / str(installed["path"])),
            metadata=metadata,
        )
        return artifact

    @staticmethod
    def _decode_content(args: Mapping[str, Any]) -> bytes:
        encoding = str(args.get("encoding", "utf-8"))
        content = str(args["content"])
        if encoding == "utf-8":
            return content.encode("utf-8")
        try:
            return base64.b64decode(content, validate=True)
        except ValueError as exc:
            raise ValueError("content is not valid base64") from exc

    def artifact_list(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        scope = str(args.get("scope", "run"))
        items = context.store.list_artifacts(
            context.envelope.workspace_id,
            context.envelope.run_id if scope == "run" else None,
        )
        return context.result(
            {"artifacts": [item.model_dump(mode="json") for item in items], "scope": scope}
        )

    def artifact_read(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        artifact = self._artifact_owned(context, str(args["artifact_id"]))
        content = self._artifact_bytes(artifact)
        textual = artifact.media_type.startswith("text/") or artifact.media_type in {
            "application/json",
            "application/xml",
            WIDGET_MEDIA_TYPE,
        }
        return context.result(
            {
                "artifact": artifact.model_dump(mode="json"),
                "encoding": "utf-8" if textual else "base64",
                "content": content.decode("utf-8")
                if textual
                else base64.b64encode(content).decode("ascii"),
            }
        )

    def artifact_create(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        artifact = self._put_artifact(
            context,
            name=str(args["name"]),
            media_type=str(args["media_type"]),
            content=self._decode_content(args),
            metadata=dict(args.get("metadata", {})) | {"created_by_tool": "artifact.create"},
        )
        return context.result(artifact.model_dump(mode="json"))

    def artifact_update(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        previous = self._artifact_owned(context, str(args["artifact_id"]))
        artifact = self._put_artifact(
            context,
            name=str(args.get("name") or previous.name),
            media_type=str(args.get("media_type") or previous.media_type),
            content=self._decode_content(args),
            metadata=dict(previous.metadata)
            | dict(args.get("metadata", {}))
            | {
                "previous_artifact_id": previous.id,
                "created_by_tool": "artifact.update",
            },
        )
        return context.result(artifact.model_dump(mode="json"))

    def artifact_compare(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        left = self._artifact_owned(context, str(args["left_artifact_id"]))
        right = self._artifact_owned(context, str(args["right_artifact_id"]))
        try:
            left_text = self._artifact_bytes(left).decode("utf-8")
            right_text = self._artifact_bytes(right).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("artifact.compare supports UTF-8 text artifacts") from exc
        diff = "".join(
            difflib.unified_diff(
                left_text.splitlines(keepends=True),
                right_text.splitlines(keepends=True),
                fromfile=left.name,
                tofile=right.name,
                n=int(args.get("context", 3)),
            )
        )
        return context.result(
            {
                "left_artifact_id": left.id,
                "right_artifact_id": right.id,
                "different": left.sha256 != right.sha256,
                "diff": diff[:2_000_000],
                "truncated": len(diff) > 2_000_000,
            }
        )

    def artifact_export(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        artifact = self._artifact_owned(context, str(args["artifact_id"]))
        installed = context.workspace.write_bytes_atomic(
            context.root,
            str(args["path"]),
            self._artifact_bytes(artifact),
            overwrite=bool(args["overwrite"]),
            max_bytes=MAX_ARTIFACT_BYTES,
        )
        return context.result({"artifact_id": artifact.id, **installed})

    def widget_create(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        manifest = validate_widget_manifest(dict(args["manifest"]))
        artifact = self._put_artifact(
            context,
            name=str(args["name"]),
            media_type=WIDGET_MEDIA_TYPE,
            content=json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode(),
            metadata={
                "interactive": True,
                "widget_kind": manifest["kind"],
                "created_by_tool": "widget.create",
            },
        )
        return context.result(artifact.model_dump(mode="json"))

    def widget_update(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        previous = self._artifact_owned(context, str(args["artifact_id"]))
        if previous.media_type != WIDGET_MEDIA_TYPE:
            raise ValueError("artifact is not a host-rendered widget")
        manifest = validate_widget_manifest(dict(args["manifest"]))
        artifact = self._put_artifact(
            context,
            name=str(args.get("name") or previous.name),
            media_type=WIDGET_MEDIA_TYPE,
            content=json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode(),
            metadata={
                "interactive": True,
                "widget_kind": manifest["kind"],
                "previous_artifact_id": previous.id,
                "created_by_tool": "widget.update",
            },
        )
        return context.result(artifact.model_dump(mode="json"))

    # Durable memory/context/orchestration -----------------------------------
    @staticmethod
    def _memory_authority(context: NativeToolContext) -> HookInvocationContext:
        envelope = context.envelope
        return HookInvocationContext(
            workspace_id=envelope.workspace_id,
            run_id=envelope.run_id,
            agent_instance_id=envelope.agent_instance_id,
            actor_type="agent",
            actor_id=envelope.agent_instance_id,
            correlation_id=envelope.correlation_id,
            # Prefer the ``evt_`` id of this call's ``tool.requested`` event, which is a
            # real journal link. The fallback is the harness ``toolcall_`` id, which at
            # least joins ``tool_invocations``; a provider id such as ``call_g684vod9``
            # resolves to nothing and must never be recorded as the cause.
            causation_id=context.tool_call_causation() or envelope.tool_call_id,
        )

    async def memory_list(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", ""))
        items = await context.memory.search_governed(
            context.envelope.workspace_id,
            query,
            str(args["namespace"]) if args.get("namespace") is not None else None,
            int(args.get("limit", 100)),
            authority=self._memory_authority(context),
        )
        return context.result({"memories": items})

    async def memory_create(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        item = await context.memory.create_candidate_governed(
            context.envelope.workspace_id,
            str(args["namespace"]),
            str(args["kind"]),
            str(args["content"]),
            [str(item) for item in args.get("source_refs", [])],
            dict(args.get("metadata", {}))
            | {"created_by_agent_instance_id": context.envelope.agent_instance_id},
            authority=self._memory_authority(context),
        )
        return context.result(item)

    def _memory_owned(self, context: NativeToolContext, memory_id: str) -> dict[str, Any]:
        item = context.store.get_memory_item(memory_id)
        if item["workspace_id"] != context.envelope.workspace_id:
            raise PolicyDenied("memory is outside the active workspace")
        return item

    async def memory_update(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        current = self._memory_owned(context, str(args["memory_id"]))
        action = str(args.get("action", "update"))
        if action in {"accept", "archive"}:
            content = str(current["content"])
            namespace = str(current["namespace"])
            kind = str(current["kind"])
            state = "accepted" if action == "accept" else "archived"
        else:
            content = str(args["content"])
            namespace = str(args["namespace"])
            kind = str(args["kind"])
            state = str(args["state"])
        # The memory facade emits the canonical transition event for every path
        # (HTTP and tool), so this handler must not append a second one.
        item = await context.memory.update_governed(
            str(args["memory_id"]),
            content=content,
            namespace=namespace,
            kind=kind,
            state=state,
            authority=self._memory_authority(context),
        )
        return context.result(item)

    async def memory_delete(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._memory_owned(context, str(args["memory_id"]))
        item = await context.memory.delete_governed(
            str(args["memory_id"]),
            authority=self._memory_authority(context),
        )
        return context.result({"memory": item, "deleted": True})

    def context_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        context_id = args.get("context_id")
        if context_id is not None:
            item = context.store.get_context_manifest(str(context_id))
            if item.get("run_id") != context.envelope.run_id:
                raise PolicyDenied("context manifest is outside the current run")
            return context.result({"manifest": item})
        items = context.store.list_context_manifests(context.envelope.run_id)[
            : int(args.get("limit", 100))
        ]
        return context.result({"manifests": items})

    def context_search(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args["query"]).casefold()
        matches = []
        for item in context.store.list_context_manifests(context.envelope.run_id):
            encoded = json.dumps(item, ensure_ascii=False, sort_keys=True)
            if query in encoded.casefold():
                matches.append(
                    {
                        "context_id": item.get("context_id"),
                        "created_at": item.get("created_at"),
                        "excerpt": self._excerpt(encoded, query),
                    }
                )
            if len(matches) >= int(args.get("limit", 100)):
                break
        return context.result({"matches": matches})

    async def context_add_source(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Propose a source for future context without bypassing memory review."""

        max_chars = int(args.get("max_chars", 100_000))
        if args.get("path") is not None:
            extracted = self._extract_document(context, str(args["path"]), max_chars)
            content = str(extracted["text"])
            source_ref = f"workspace:{args['path']}"
            media_type = str(extracted["media_type"])
            adapter = str(extracted["adapter"])
        else:
            artifact = self._artifact_owned(context, str(args["artifact_id"]))
            if artifact.size_bytes > MAX_ARTIFACT_BYTES:
                raise ValueError("artifact exceeds context-source size limit")
            raw = Path(artifact.storage_path).read_bytes()
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("context sources must contain extractable UTF-8 text") from exc
            content = content[:max_chars]
            source_ref = f"artifact:{artifact.id}"
            media_type = artifact.media_type
            adapter = "artifact-utf8"
        if not content.strip():
            raise ValueError("context source produced no text")
        item = await context.memory.create_candidate_governed(
            context.envelope.workspace_id,
            str(args.get("namespace", "context-sources")),
            "source",
            content,
            [source_ref],
            {
                "context_source": True,
                "label": str(args.get("label") or source_ref),
                "media_type": media_type,
                "adapter": adapter,
                "run_id": context.envelope.run_id,
                "created_by_agent_instance_id": context.envelope.agent_instance_id,
            },
            authority=self._memory_authority(context),
        )
        return context.result(
            {
                "memory": item,
                "source_ref": source_ref,
                "requires_acceptance": True,
            }
        )

    @staticmethod
    def _excerpt(text: str, folded_query: str, radius: int = 300) -> str:
        folded = text.casefold()
        position = folded.find(folded_query)
        if position < 0:
            return text[: radius * 2]
        return text[max(0, position - radius) : position + len(folded_query) + radius]

    def _conversation_items(self, context: NativeToolContext) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for event in context.store.list_events(context.envelope.run_id, limit=10_000):
            if event.event_kind in {
                "turn.started",
                "agent.message_sent",
                "model.request_completed",
            }:
                content = (
                    event.payload.get("content")
                    or event.payload.get("message")
                    or event.payload.get("text")
                )
                if isinstance(content, str):
                    items.append(
                        {
                            "kind": event.event_kind,
                            "sequence": event.sequence,
                            "occurred_at": event.occurred_at,
                            "actor": event.actor.model_dump(mode="json"),
                            "content": content,
                        }
                    )
        known = {(str(item["kind"]), str(item["content"])) for item in items}
        for message in context.store.list_agent_messages(context.envelope.run_id):
            key = ("agent.message", message.content)
            if key not in known:
                items.append(
                    {
                        "kind": "agent.message",
                        "sequence": None,
                        "occurred_at": message.created_at,
                        "actor": {"type": "agent", "id": message.sender_agent_instance_id},
                        "content": message.content,
                        "recipient_agent_instance_id": message.recipient_agent_instance_id,
                    }
                )
        return sorted(
            items, key=lambda item: (str(item["occurred_at"]), int(item["sequence"] or 0))
        )

    def conversation_search(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        query = str(args["query"]).casefold()
        limit = int(args.get("limit", 100))
        matches = [
            item
            for item in self._conversation_items(context)
            if query in str(item["content"]).casefold()
        ]
        return context.result(
            {
                "messages": matches[-limit:],
                "match_count": len(matches),
                "truncated": len(matches) > limit,
            }
        )

    def conversation_read(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        limit = int(args.get("limit", 100))
        items = self._conversation_items(context)
        return context.result(
            {
                "messages": items[-limit:],
                "message_count": len(items),
                "truncated": len(items) > limit,
            }
        )

    def run_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        run = context.store.get_run(context.envelope.run_id)
        tasks = context.store.list_tasks(run.id)
        counts = Counter(item.state.value for item in tasks)
        return context.result(
            {
                "run": run.model_dump(mode="json"),
                "task_counts": dict(counts),
                "task_count": len(tasks),
                "agent_count": len(context.store.list_agent_instances(run.id)),
                "execution_count": len(context.store.list_execution_jobs(run.id)),
            }
        )

    def team_status(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        agents = {
            item.id: item for item in context.store.list_agent_instances(context.envelope.run_id)
        }
        teams = []
        for team in context.store.list_team_instances(context.envelope.run_id):
            teams.append(
                {
                    **team.model_dump(mode="json"),
                    "members": [
                        agents[item].model_dump(mode="json")
                        for item in team.member_ids
                        if item in agents
                    ],
                }
            )
        return context.result(
            {
                "teams": teams,
                "unattached_agents": [
                    item.model_dump(mode="json")
                    for identifier, item in agents.items()
                    if not any(identifier in team["member_ids"] for team in teams)
                ],
            }
        )

    def execution_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        items = context.store.list_execution_jobs(context.envelope.run_id)
        state = args.get("state")
        if state is not None:
            items = [item for item in items if item["state"] == str(state)]
        limit = int(args.get("limit", 100))
        safe_items = [execution_job_projection(item) for item in items[-limit:]]
        return context.result(
            {"executions": safe_items, "match_count": len(items), "truncated": len(items) > limit}
        )

    def schedule_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        schedule_id = args.get("schedule_id")
        if schedule_id is not None:
            item = context.store.get_schedule(str(schedule_id))
            if item.workspace_id != context.envelope.workspace_id:
                raise PolicyDenied("schedule is outside the active workspace")
            return context.result({"schedule": item.model_dump(mode="json")})
        items = context.store.list_schedules(
            context.envelope.workspace_id,
            include_archived=bool(args.get("include_archived", False)),
        )
        return context.result({"schedules": [item.model_dump(mode="json") for item in items]})

    async def schedule_manage(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        service = self.schedule_service
        if service is None:
            raise RuntimeError(
                "schedule service is unavailable until application binding completes"
            )
        action = str(args["action"])
        if action == "create":
            request = ScheduleCreate.model_validate(
                {key: value for key, value in args.items() if key != "action"}
            )
            created = await service.create(context.envelope.workspace_id, request)
            return context.result(created.model_dump(mode="json"))

        schedule_id = str(args["schedule_id"])
        current = service.get(schedule_id)
        if current.workspace_id != context.envelope.workspace_id:
            raise PolicyDenied("schedule is outside the active workspace")
        if action == "update":
            updated = await service.update(
                schedule_id,
                ScheduleUpdate.model_validate(dict(args["changes"])),
            )
            return context.result(updated.model_dump(mode="json"))
        if action in {"pause", "resume"}:
            updated = await service.set_enabled(schedule_id, action == "resume")
            return context.result(updated.model_dump(mode="json"))
        if action == "archive":
            updated = await service.archive(schedule_id)
            return context.result(updated.model_dump(mode="json"))
        if action == "run_now":
            run = await service.run_now(schedule_id)
            return context.result(
                {
                    "schedule_id": schedule_id,
                    "run": run.model_dump(mode="json"),
                }
            )
        raise ValueError(f"unsupported schedule action {action!r}")

    def agent_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        instance_id = args.get("agent_instance_id")
        if instance_id is not None:
            agent = context.store.get_agent_instance(str(instance_id))
            if agent.run_id != context.envelope.run_id:
                raise PolicyDenied("agent is outside the current run")
            return context.result(
                {
                    "agent": agent.model_dump(mode="json"),
                    "effective_tools": sorted(context.store.get_effective_grants(agent.id)),
                }
            )
        items = context.store.list_agent_instances(context.envelope.run_id)
        return context.result(
            {
                "agents": [
                    {
                        "agent": item.model_dump(mode="json"),
                        "effective_tools": sorted(context.store.get_effective_grants(item.id)),
                    }
                    for item in items
                ]
            }
        )

    async def agent_message(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        recipient = context.store.get_agent_instance(str(args["recipient_agent_instance_id"]))
        if recipient.run_id != context.envelope.run_id:
            raise PolicyDenied("recipient agent is outside the current run")
        task_id = args.get("task_id")
        if (
            task_id is not None
            and context.store.get_task(str(task_id)).run_id != context.envelope.run_id
        ):
            raise PolicyDenied("task is outside the current run")
        bus = AgentMessageBus(context.store, context.factory.journal)
        message = await bus.send(
            AgentMessageCreate.model_validate(
                {
                    "run_id": context.envelope.run_id,
                    "sender_agent_instance_id": context.envelope.agent_instance_id,
                    "recipient_agent_instance_id": recipient.id,
                    "task_id": str(task_id) if task_id is not None else None,
                    "message_type": str(args["message_type"]),
                    "content": str(args["content"]),
                    "refs": [],
                    "correlation_id": context.envelope.correlation_id,
                    "causation_id": context.envelope.tool_call_id,
                }
            )
        )
        return context.result(message.model_dump(mode="json"))

    async def agent_wait(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        instance_id = str(args["agent_instance_id"])
        timeout_seconds = float(args.get("timeout_seconds", 10))
        terminal = {
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.EXPIRED,
        }
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            agent = context.store.get_agent_instance(instance_id)
            if agent.run_id != context.envelope.run_id:
                raise PolicyDenied("agent is outside the current run")
            if agent.state in terminal:
                return context.result(
                    {
                        "agent": agent.model_dump(mode="json"),
                        "terminal": True,
                        "timed_out": False,
                    }
                )
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return context.result(
                    {
                        "agent": agent.model_dump(mode="json"),
                        "terminal": False,
                        "timed_out": True,
                    }
                )
            await asyncio.sleep(min(0.1, remaining))

    async def agent_cancel(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        instance_id = str(args["agent_instance_id"])
        if instance_id == context.envelope.agent_instance_id:
            raise Conflict("an agent cannot cancel itself through agent.cancel")
        agent = context.store.get_agent_instance(instance_id)
        if agent.run_id != context.envelope.run_id:
            raise PolicyDenied("agent is outside the current run")
        if agent.state in {
            AgentState.COMPLETED,
            AgentState.FAILED,
            AgentState.CANCELLED,
            AgentState.EXPIRED,
        }:
            return context.result(
                {
                    "agent": agent.model_dump(mode="json"),
                    "cancelled": agent.state is AgentState.CANCELLED,
                    "changed": False,
                }
            )
        if agent.state not in {AgentState.CREATED, AgentState.WAITING}:
            raise Conflict(
                "running agents require runtime cancellation; agent.cancel only cancels "
                "created or waiting instances"
            )
        # Offloaded whole: the state transition and its cancellation event must
        # commit together, and the transaction binding them is thread-local.
        updated, event = await offload_in_transaction(
            context.store, _cancel_agent_atomically, context, agent, args
        )
        await context.factory.journal.hub.publish(event)
        return context.result(
            {
                "agent": updated.model_dump(mode="json"),
                "cancelled": True,
                "changed": True,
            }
        )

    # Code and Git -----------------------------------------------------------
    @staticmethod
    def _language_suffixes(language: str) -> set[str] | None:
        return {
            "python": {".py", ".pyi"},
            "javascript": {".js", ".jsx", ".mjs", ".cjs"},
            "typescript": {".ts", ".tsx", ".mts", ".cts"},
            "json": {".json", ".jsonl"},
            "yaml": {".yaml", ".yml"},
            "markdown": {".md", ".mdx"},
            "rust": {".rs"},
            "go": {".go"},
            "any": None,
        }[language]

    def code_search(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        adapted = {
            "query": args["query"],
            "path": args.get("path", "."),
            "regex": args.get("regex", False),
            "case_sensitive": False,
            "limit": args.get("limit", 100),
        }
        result = self.workspace_search(context, adapted)["result"]
        suffixes = self._language_suffixes(str(args.get("language", "any")))
        if suffixes is not None:
            result["matches"] = [
                item
                for item in result["matches"]
                if Path(str(item["path"])).suffix.casefold() in suffixes
            ]
        result["language"] = str(args.get("language", "any"))
        return context.result(result)

    def _source_files(
        self, context: NativeToolContext, relative: str, limit: int = 2_000
    ) -> list[Path]:
        base = self._safe_path(context.root, relative)
        selected: list[Path] = []
        for item in self._iter_workspace_files(
            base,
            max_entries=max(20_000, limit * 10),
            excluded_parts=EXCLUDED_PARTS,
        ):
            if (
                not any(part in EXCLUDED_PARTS for part in item.relative_to(context.root).parts)
                and item.stat().st_size <= MAX_TEXT_BYTES
            ):
                selected.append(item)
                if len(selected) >= limit:
                    break
        return selected

    def code_symbols(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).casefold()
        limit = int(args.get("limit", 100))
        symbols: list[dict[str, Any]] = []
        fallback = re.compile(
            r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|type|const|let|var|def|fn|struct|enum)\s+([A-Za-z_$][\w$]*)"
        )
        for path in self._source_files(context, str(args.get("path", "."))):
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            relative = str(path.relative_to(context.root))
            if path.suffix in {".py", ".pyi"}:
                try:
                    tree = ast.parse(text, filename=relative)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                        kind = "class" if isinstance(node, ast.ClassDef) else "function"
                        symbols.append(
                            {
                                "name": node.name,
                                "kind": kind,
                                "path": relative,
                                "line": node.lineno,
                                "end_line": getattr(node, "end_lineno", node.lineno),
                            }
                        )
            else:
                for line_number, line in enumerate(text.splitlines(), 1):
                    match = fallback.match(line)
                    if match:
                        symbols.append(
                            {
                                "name": match.group(1),
                                "kind": "definition",
                                "path": relative,
                                "line": line_number,
                                "end_line": line_number,
                            }
                        )
            if len(symbols) >= limit * 5:
                break
        if query:
            symbols = [item for item in symbols if query in str(item["name"]).casefold()]
        symbols = sorted(symbols, key=lambda item: (str(item["path"]), int(item["line"])))
        return context.result(
            {
                "symbols": symbols[:limit],
                "match_count": len(symbols),
                "truncated": len(symbols) > limit,
            }
        )

    def code_references(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        symbol = str(args["symbol"])
        limit = int(args.get("limit", 100))
        suffixes = self._language_suffixes(str(args.get("language", "any")))
        definitions = self.code_symbols(
            context,
            {
                "path": args.get("path", "."),
                "query": symbol,
                "limit": min(1000, max(limit, 100)),
            },
        )["result"]["symbols"]
        definition_locations = {
            (str(item["path"]), int(item["line"]))
            for item in definitions
            if str(item["name"]) == symbol
        }
        pattern = re.compile(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])")
        matches: list[dict[str, Any]] = []
        total = 0
        for path in self._source_files(context, str(args.get("path", "."))):
            if suffixes is not None and path.suffix.casefold() not in suffixes:
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            relative = str(path.relative_to(context.root))
            for line_number, line in enumerate(lines, 1):
                columns = [match.start() + 1 for match in pattern.finditer(line)]
                if not columns:
                    continue
                total += len(columns)
                if len(matches) < limit:
                    matches.append(
                        {
                            "path": relative,
                            "line": line_number,
                            "columns": columns,
                            "occurrences": len(columns),
                            "definition": (relative, line_number) in definition_locations,
                            "text": line[:4_000],
                        }
                    )
        return context.result(
            {
                "symbol": symbol,
                "references": matches,
                "occurrence_count": total,
                "line_count": len(matches),
                "truncated": total > sum(item["occurrences"] for item in matches),
            }
        )

    def code_diagnostics(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        limit = int(args.get("limit", 100))
        diagnostics: list[dict[str, Any]] = []
        checked = 0
        for path in self._source_files(context, str(args.get("path", "."))):
            if path.suffix not in {".py", ".pyi", ".json", ".jsonl", ".yaml", ".yml"}:
                continue
            checked += 1
            relative = str(path.relative_to(context.root))
            try:
                text = path.read_text(encoding="utf-8")
                if path.suffix in {".py", ".pyi"}:
                    ast.parse(text, filename=relative)
                elif path.suffix == ".json":
                    json.loads(text)
                elif path.suffix == ".jsonl":
                    for number, line in enumerate(text.splitlines(), 1):
                        if line.strip():
                            try:
                                json.loads(line)
                            except json.JSONDecodeError as exc:
                                raise ValueError(f"line {number}: {exc.msg}") from exc
                else:
                    yaml.safe_load(text)
            except (
                SyntaxError,
                json.JSONDecodeError,
                yaml.YAMLError,
                UnicodeDecodeError,
                ValueError,
            ) as exc:
                diagnostics.append(
                    {
                        "path": relative,
                        "severity": "error",
                        "line": int(
                            getattr(exc, "lineno", 0)
                            or getattr(getattr(exc, "problem_mark", None), "line", -1) + 1
                        ),
                        "column": int(
                            getattr(exc, "offset", 0)
                            or getattr(getattr(exc, "problem_mark", None), "column", -1) + 1
                        ),
                        "message": str(exc),
                    }
                )
                if len(diagnostics) >= limit:
                    break
        return context.result(
            {
                "diagnostics": diagnostics,
                "checked_files": checked,
                "valid": not diagnostics,
                "truncated": len(diagnostics) >= limit,
            }
        )

    def _git(
        self, context: NativeToolContext, argv: Sequence[str], timeout: int = 30
    ) -> dict[str, Any]:
        self._validate_git_repository(context.root)
        git_binary = shutil.which("git", path=os.environ.get("PATH", "/usr/bin:/bin"))
        if git_binary is None:
            raise FileNotFoundError("Git is unavailable on this host")
        result = self._run_command(
            hardened_git_argv(git_binary, argv, read_only=False),
            context.root,
            timeout=timeout,
            extra_env=hardened_git_environment(context.root, read_only=False),
        )
        if result["exit_code"] != 0:
            raise ValueError(str(result["stderr"] or result["stdout"]).strip())
        return result

    @staticmethod
    def _validate_git_repository(root: Path) -> None:
        """Reject repository-controlled Git features that can execute host commands."""
        require_git_repository(root)

    def git_status(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        result = self._git(
            context, ["status", "--porcelain=v2", "--branch", "--untracked-files=normal"]
        )
        return context.result(
            {
                "porcelain": result["stdout"],
                "clean": not any(
                    line and not line.startswith("#") for line in str(result["stdout"]).splitlines()
                ),
            }
        )

    def git_log(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        argv = [
            "log",
            f"-{int(args.get('limit', 20))}",
            "--date=iso-strict",
            "--pretty=format:%H%x1f%P%x1f%an%x1f%ae%x1f%ad%x1f%s%x1e",
        ]
        if args.get("path") is not None:
            self._safe_path(context.root, str(args["path"]), allow_missing=True)
            argv.extend(["--", str(self._relative(str(args["path"])))])
        output = str(self._git(context, argv)["stdout"])
        commits = []
        for record in output.strip("\x1e\n").split("\x1e") if output.strip() else []:
            fields = record.strip().split("\x1f")
            if len(fields) == 6:
                commits.append(
                    dict(
                        zip(
                            (
                                "commit",
                                "parents",
                                "author_name",
                                "author_email",
                                "authored_at",
                                "subject",
                            ),
                            fields,
                            strict=True,
                        )
                    )
                )
        return context.result({"commits": commits})

    def git_show(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        revision = str(args["revision"])
        if revision.startswith("-") or "\x00" in revision:
            raise ValueError("invalid revision")
        argv = [
            "show",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--format=fuller",
            revision,
        ]
        if args.get("path") is not None:
            argv.extend(["--", str(self._relative(str(args["path"])))])
        result = self._git(context, argv)
        value = str(result["stdout"])
        return context.result(
            {
                "revision": revision,
                "content": value[:2_000_000],
                "truncated": len(value) > 2_000_000,
            }
        )

    def git_blame(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        self._regular_file(context.root, str(args["path"]), MAX_COPY_BYTES)
        argv = ["blame", "--line-porcelain"]
        if args.get("start_line") is not None:
            start = int(args["start_line"])
            end = int(args.get("end_line", start))
            if end < start or end - start > 5_000:
                raise ValueError("invalid or excessive line range")
            argv.extend(["-L", f"{start},{end}"])
        argv.extend(["--", str(self._relative(str(args["path"])))])
        output = str(self._git(context, argv)["stdout"])
        return context.result(
            {
                "path": str(args["path"]),
                "porcelain": output[:2_000_000],
                "truncated": len(output) > 2_000_000,
            }
        )

    def git_branches(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        output = str(
            self._git(
                context,
                [
                    "for-each-ref",
                    "--format=%(refname)%00%(objectname)%00%(upstream:short)%00%(HEAD)",
                    "refs/heads",
                    "refs/remotes",
                ],
            )["stdout"]
        )
        branches = []
        for line in output.splitlines():
            fields = line.split("\x00")
            if len(fields) == 4:
                branches.append(
                    {
                        "ref": fields[0],
                        "commit": fields[1],
                        "upstream": fields[2] or None,
                        "current": fields[3] == "*",
                    }
                )
        return context.result({"branches": branches})

    def git_stage(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        paths = [str(self._relative(str(item))) for item in args["paths"]]
        for item in paths:
            self._safe_path(context.root, item, allow_missing=False)
        self._git(context, ["add", "--", *paths])
        return context.result(
            {"staged_paths": paths, "status": self.git_status(context, {})["result"]}
        )

    def git_commit(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        result = self._git(
            context,
            ["commit", "--no-verify", "--no-gpg-sign", "-m", str(args["message"])],
            timeout=60,
        )
        commit = str(self._git(context, ["rev-parse", "HEAD"])["stdout"]).strip()
        return context.result({"commit": commit, "output": result["stdout"]})

    def git_diff(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        argv = [
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            f"--unified={int(args.get('context', 3))}",
        ]
        if bool(args.get("staged", False)):
            argv.append("--cached")
        if args.get("path") is not None:
            argv.extend(["--", str(self._relative(str(args["path"])))])
        output = str(self._git(context, argv)["stdout"])
        return context.result(
            {
                "diff": output[:2_000_000],
                "staged": bool(args.get("staged", False)),
                "truncated": len(output) > 2_000_000,
            }
        )

    # Managed processes and checks ------------------------------------------
    def _owned_process(self, context: NativeToolContext, process_id: str) -> _ManagedProcess:
        try:
            process = self.processes[process_id]
        except KeyError as exc:
            raise ValueError(f"unknown managed process {process_id!r}") from exc
        if (
            process.workspace_id != context.envelope.workspace_id
            or process.run_id != context.envelope.run_id
        ):
            raise PolicyDenied("managed process is outside the current run")
        return process

    @staticmethod
    def _refresh_process(process: _ManagedProcess) -> None:
        if process.process.returncode is not None and process.completed_at is None:
            process.completed_at = iso_now()
            process.stdout_file.close()
            process.stderr_file.close()

    async def process_start(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        self._require_development_host_execution("process.start")
        argv = [str(item) for item in args["argv"]]
        executable = Path(argv[0]).name
        if executable not in self.PROCESS_ALLOWED or Path(argv[0]).name != argv[0]:
            raise PolicyDenied(f"executable {executable!r} is not in the native process allowlist")
        resolved_executable = shutil.which(executable, path=os.environ.get("PATH", "/usr/bin:/bin"))
        if resolved_executable is None:
            raise FileNotFoundError(f"allowlisted executable {executable!r} is unavailable")
        argv[0] = resolved_executable
        cwd = self._safe_path(context.root, str(args.get("cwd", ".")))
        if not cwd.is_dir():
            raise NotADirectoryError(str(cwd))
        requested_env = {str(key): str(value) for key, value in dict(args.get("env", {})).items()}
        reserved = {"PATH", "HOME", "PUNTY_PROCESS_ID", "LD_PRELOAD", "PYTHONPATH"}
        refused = sorted(set(requested_env) & reserved)
        if refused:
            raise PolicyDenied(f"process environment may not override: {', '.join(refused)}")
        process_id = f"proc_{hashlib.sha256(f'{context.envelope.tool_call_id}:{iso_now()}'.encode()).hexdigest()[:20]}"
        hook_context = HookInvocationContext(
            workspace_id=context.envelope.workspace_id,
            run_id=context.envelope.run_id,
            agent_instance_id=context.envelope.agent_instance_id,
            actor_type="agent",
            actor_id=context.envelope.agent_instance_id,
            correlation_id=context.envelope.correlation_id,
            causation_id=context.envelope.tool_call_id,
            payload={
                "process_id": process_id,
                "executable": executable,
                "argument_count": len(argv),
                "environment_key_count": len(requested_env),
                "cwd_depth": len(cwd.relative_to(context.root).parts),
                "owner": "native_managed_process",
            },
        )
        await dispatch_before(
            self.workspace.hooks,
            LifecyclePoint.PROCESS_BEFORE_SPAWN,
            hook_context,
        )
        state_root = context.root / ".harness" / "processes" / process_id
        state_root.mkdir(parents=True, exist_ok=False)
        stdout_path = state_root / "stdout.log"
        stderr_path = state_root / "stderr.log"
        stdout_file = stdout_path.open("wb")
        stderr_file = stderr_path.open("wb")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(context.root),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PUNTY_PROCESS_ID": process_id,
        }
        env.update(requested_env)
        try:
            child = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
            )
        except Exception:
            stdout_file.close()
            stderr_file.close()
            raise
        managed = _ManagedProcess(
            id=process_id,
            run_id=context.envelope.run_id,
            workspace_id=context.envelope.workspace_id,
            agent_instance_id=context.envelope.agent_instance_id,
            argv=argv,
            cwd=str(cwd.relative_to(context.root)),
            process=child,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            stdout_file=stdout_file,
            stderr_file=stderr_file,
            started_at=iso_now(),
        )
        self.processes[process_id] = managed
        await dispatch_observer(
            self.workspace.hooks,
            LifecyclePoint.PROCESS_AFTER_SPAWN,
            hook_context.model_copy(
                update={
                    "payload": {
                        "process_id": process_id,
                        "owner": "native_managed_process",
                        "spawned": True,
                    }
                }
            ),
        )
        watcher = asyncio.create_task(
            self._watch_managed_process(managed, hook_context),
            name=f"managed-process-exit-{process_id}",
        )
        self._process_watchers.add(watcher)
        watcher.add_done_callback(self._process_watchers.discard)
        return context.result(managed.snapshot())

    async def _watch_managed_process(
        self,
        process: _ManagedProcess,
        hook_context: HookInvocationContext,
    ) -> None:
        try:
            return_code = await process.process.wait()
        except asyncio.CancelledError:
            raise
        self._refresh_process(process)
        if process.hook_exit_emitted:
            return
        process.hook_exit_emitted = True
        await dispatch_observer(
            self.workspace.hooks,
            LifecyclePoint.PROCESS_ON_EXIT,
            hook_context.model_copy(
                update={
                    "payload": {
                        "process_id": process.id,
                        "owner": "native_managed_process",
                        "completed": True,
                        "return_code": return_code,
                    }
                }
            ),
        )

    def process_status(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("process_id") is not None:
            process = self._owned_process(context, str(args["process_id"]))
            self._refresh_process(process)
            return context.result({"process": process.snapshot()})
        items = []
        for process in self.processes.values():
            if (
                process.workspace_id == context.envelope.workspace_id
                and process.run_id == context.envelope.run_id
            ):
                self._refresh_process(process)
                items.append(process.snapshot())
        return context.result({"processes": items})

    def process_logs(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        process = self._owned_process(context, str(args["process_id"]))
        self._refresh_process(process)
        max_bytes = int(args.get("max_bytes", 200_000))

        def tail(path: Path) -> str:
            size = path.stat().st_size
            with path.open("rb") as stream:
                stream.seek(max(0, size - max_bytes))
                return stream.read().decode("utf-8", errors="replace")

        return context.result(
            {
                "process": process.snapshot(),
                "stdout": tail(process.stdout_path),
                "stderr": tail(process.stderr_path),
            }
        )

    async def process_input(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        process = self._owned_process(context, str(args["process_id"]))
        if process.process.returncode is not None or process.process.stdin is None:
            raise ValueError("process stdin is no longer available")
        payload = str(args["content"]).encode()
        process.process.stdin.write(payload)
        await process.process.stdin.drain()
        if bool(args.get("close", False)):
            process.process.stdin.close()
            await process.process.stdin.wait_closed()
        return context.result(
            {
                "process_id": process.id,
                "bytes_written": len(payload),
                "stdin_closed": bool(args.get("close", False)),
            }
        )

    async def process_stop(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        process = self._owned_process(context, str(args["process_id"]))
        if process.process.returncode is None:
            process.process.terminate()
            try:
                await asyncio.wait_for(process.process.wait(), timeout=3)
            except TimeoutError:
                process.process.kill()
                await process.process.wait()
        self._refresh_process(process)
        return context.result(process.snapshot())

    def test_discover(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        limit = int(args.get("limit", 100))
        tests: list[dict[str, Any]] = []
        python_pattern = re.compile(r"^\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\(")
        js_pattern = re.compile(r"^\s*(?:it|test|describe)\s*\(\s*['\"]([^'\"]+)")
        for path in self._source_files(context, str(args.get("path", "."))):
            name = path.name
            if not (
                name.startswith("test_")
                or name.endswith(
                    (".test.js", ".test.ts", ".spec.js", ".spec.ts", ".test.tsx", ".spec.tsx")
                )
            ):
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except UnicodeDecodeError:
                continue
            for number, line in enumerate(lines, 1):
                match = (
                    python_pattern.match(line) if path.suffix == ".py" else js_pattern.match(line)
                )
                if match:
                    tests.append(
                        {
                            "path": str(path.relative_to(context.root)),
                            "line": number,
                            "name": match.group(1),
                            "framework": "pytest" if path.suffix == ".py" else "javascript",
                        }
                    )
                if len(tests) >= limit:
                    return context.result({"tests": tests, "truncated": True})
        return context.result({"tests": tests, "truncated": False})

    def quality_run(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        self._require_development_host_execution("quality.run")
        check = str(args["check"])
        paths = [str(self._relative(str(item))) for item in args.get("paths", [])]
        for item in paths:
            self._safe_path(context.root, item, allow_missing=False)
        commands = {
            "pytest": ["python", "-m", "pytest", "-q", *paths],
            "ruff": ["python", "-m", "ruff", "check", *(paths or ["."])],
            "mypy": ["python", "-m", "mypy", *(paths or ["."])],
            "npm-test": ["npm", "test", "--", "--run"],
            "npm-check": ["npm", "run", "check"],
            "compileall": ["python", "-m", "compileall", "-q", *(paths or ["."])],
        }
        result = self._run_command(
            commands[check], context.root, timeout=int(args.get("timeout_seconds", 120))
        )
        return context.result({"check": check, **result, "succeeded": result["exit_code"] == 0})

    def test_run(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        self._require_development_host_execution("test.run")
        paths = [str(self._relative(str(item))) for item in args.get("paths", [])]
        argv = ["python", "-m", "pytest", "-q", f"--maxfail={int(args.get('max_failures', 1))}"]
        if args.get("keyword") is not None:
            argv.extend(["-k", str(args["keyword"])])
        argv.extend(paths)
        result = self._run_command(
            argv, context.root, timeout=int(args.get("timeout_seconds", 300))
        )
        return context.result({**result, "succeeded": result["exit_code"] == 0})

    # Documents, data, and media --------------------------------------------
    def _extract_document(
        self, context: NativeToolContext, relative: str, max_chars: int = 2_000_000
    ) -> dict[str, Any]:
        path = self._regular_file(context.root, relative, MAX_ARCHIVE_BYTES)
        suffix = path.suffix.casefold()
        media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        adapter = "utf-8"
        text: str
        safe_text_suffixes = {
            ".txt",
            ".md",
            ".rst",
            ".csv",
            ".tsv",
            ".json",
            ".jsonl",
            ".yaml",
            ".yml",
            ".xml",
            ".svg",
            ".py",
            ".pyi",
            ".js",
            ".jsx",
            ".mjs",
            ".cjs",
            ".ts",
            ".tsx",
            ".css",
            ".scss",
            ".sql",
            ".sh",
            ".toml",
            ".ini",
            ".cfg",
            ".rs",
            ".go",
            ".java",
            ".c",
            ".h",
            ".cpp",
            ".hpp",
            ".html",
            ".htm",
        }
        if suffix not in safe_text_suffixes:
            raise PolicyDenied(
                "complex document parsing requires a sandboxed parser adapter; "
                "document.extract currently accepts bounded UTF-8 text and HTML only"
            )
        if suffix not in {".html", ".htm"}:
            text = path.read_text(encoding="utf-8")
        else:
            parser = _PlainTextParser()
            parser.feed(path.read_text(encoding="utf-8"))
            text = parser.text()
            adapter = "html.parser"
        return {
            "path": relative,
            "media_type": media_type,
            "adapter": adapter,
            "parser_isolation": "stdlib_in_process",
            "text": text[:max_chars],
            "characters": len(text),
            "truncated": len(text) > max_chars,
        }

    def document_extract(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        return context.result(
            self._extract_document(
                context, str(args["path"]), int(args.get("max_chars", 2_000_000))
            )
        )

    def document_compare(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        left = self._extract_document(context, str(args["left_path"]))
        right = self._extract_document(context, str(args["right_path"]))
        diff = "".join(
            difflib.unified_diff(
                str(left["text"]).splitlines(keepends=True),
                str(right["text"]).splitlines(keepends=True),
                fromfile=str(args["left_path"]),
                tofile=str(args["right_path"]),
                n=int(args.get("context", 3)),
            )
        )
        return context.result(
            {
                "left": {key: value for key, value in left.items() if key != "text"},
                "right": {key: value for key, value in right.items() if key != "text"},
                "different": str(left["text"]) != str(right["text"]),
                "diff": diff[:2_000_000],
                "truncated": len(diff) > 2_000_000,
            }
        )

    def document_compose(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        target_relative = str(args["path"])
        target = self._ensure_parent(context.root, target_relative)
        if target.exists() and not bool(args["overwrite"]):
            raise FileExistsError(target_relative)
        content = str(args["content"])
        if re.search(r"(?i)(?:https?|ftp|file)://", content):
            raise PolicyDenied(
                "host document composition refuses external resource URLs; add local "
                "workspace resources or use a governed connector"
            )
        output_format = str(args["format"])
        if output_format == "markdown":
            installed = context.workspace.write_bytes_atomic(
                context.root,
                target_relative,
                content.encode(),
                overwrite=bool(args["overwrite"]),
                max_bytes=MAX_ARTIFACT_BYTES,
            )
            return context.result({**installed, "format": output_format, "adapter": "native"})
        raise PolicyDenied("non-Markdown document composition requires a sandboxed parser adapter")

    def _spreadsheet_rows(
        self, context: NativeToolContext, relative: str, limit: int = 100_000
    ) -> tuple[list[str], list[dict[str, Any]]]:
        path = self._regular_file(context.root, relative, MAX_ARCHIVE_BYTES)
        if path.suffix.casefold() not in {".csv", ".tsv"}:
            raise PolicyDenied(
                "office spreadsheet conversion requires a sandboxed LibreOffice adapter; "
                "spreadsheet query/transform currently accept CSV and TSV only"
            )
        delimiter = "\t" if path.suffix.casefold() == ".tsv" else ","
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter=delimiter)
            columns = [str(item) for item in (reader.fieldnames or [])]
            rows = [
                {str(key): value for key, value in row.items()}
                for _, row in zip(range(limit), reader, strict=False)
            ]
        return columns, rows

    @staticmethod
    def _coerce_number(value: Any) -> float | None:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value.strip().replace(",", ""))
            except ValueError:
                return None
        return None

    @classmethod
    def _where_match(cls, row: Mapping[str, Any], condition: Mapping[str, Any] | None) -> bool:
        if not condition:
            return True
        left = row.get(str(condition["column"]))
        right = condition["value"]
        operator = str(condition["operator"])
        if operator == "eq":
            return str(left) == str(right)
        if operator == "ne":
            return str(left) != str(right)
        if operator == "contains":
            return str(right).casefold() in str(left).casefold()
        left_number, right_number = cls._coerce_number(left), cls._coerce_number(right)
        if left_number is None or right_number is None:
            return False
        return {
            "gt": left_number > right_number,
            "gte": left_number >= right_number,
            "lt": left_number < right_number,
            "lte": left_number <= right_number,
        }[operator]

    def spreadsheet_query(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        columns, rows = self._spreadsheet_rows(context, str(args["path"]))
        filtered = [row for row in rows if self._where_match(row, args.get("where"))]
        selected = [str(item) for item in args.get("columns", [])] or columns
        unknown = sorted(set(selected) - set(columns))
        if unknown:
            raise ValueError(f"unknown columns: {', '.join(unknown)}")
        sort_by = args.get("sort_by")
        if sort_by is not None:
            if str(sort_by) not in columns:
                raise ValueError(f"unknown sort column {sort_by!r}")
            filtered.sort(
                key=lambda row: (
                    self._coerce_number(row.get(str(sort_by))) is None,
                    self._coerce_number(row.get(str(sort_by))) or str(row.get(str(sort_by))),
                ),
                reverse=bool(args.get("descending", False)),
            )
        limit = int(args.get("limit", 100))
        projected = [{column: row.get(column) for column in selected} for row in filtered[:limit]]
        return context.result(
            {
                "columns": selected,
                "rows": projected,
                "match_count": len(filtered),
                "truncated": len(filtered) > limit,
            }
        )

    def _write_csv(
        self,
        context: NativeToolContext,
        relative: str,
        columns: list[str],
        rows: Iterable[Mapping[str, Any]],
        overwrite: bool,
    ) -> dict[str, Any]:
        stream = io.StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
        return context.workspace.write_bytes_atomic(
            context.root,
            relative,
            stream.getvalue().encode(),
            overwrite=overwrite,
            max_bytes=MAX_ARCHIVE_BYTES,
        )

    def spreadsheet_transform(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        columns, rows = self._spreadsheet_rows(context, str(args["path"]))
        selected = [str(item) for item in args.get("columns", [])] or columns
        unknown = sorted(set(selected) - set(columns))
        if unknown:
            raise ValueError(f"unknown columns: {', '.join(unknown)}")
        rename = {str(key): str(value) for key, value in dict(args.get("rename", {})).items()}
        output_columns = [rename.get(column, column) for column in selected]
        if len(set(output_columns)) != len(output_columns):
            raise ValueError("renamed columns must be unique")
        transformed = [
            {rename.get(column, column): row.get(column) for column in selected}
            for row in rows
            if self._where_match(row, args.get("where"))
        ]
        installed = self._write_csv(
            context, str(args["target_path"]), output_columns, transformed, bool(args["overwrite"])
        )
        return context.result({**installed, "rows": len(transformed), "columns": output_columns})

    @staticmethod
    def _cell_coordinates(reference: str) -> tuple[int, int]:
        match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", reference.upper())
        if match is None:
            raise ValueError(f"invalid A1 cell reference {reference!r}")
        column = 0
        for character in match.group(1):
            column = column * 26 + ord(character) - ord("A") + 1
        return int(match.group(2)), column

    @staticmethod
    def _xlsx_cell_value(cell: ET.Element, edit: Mapping[str, Any], namespace: str) -> None:
        for child in list(cell):
            cell.remove(child)
        cell.attrib.pop("t", None)
        if "formula" in edit:
            formula = str(edit["formula"])
            if formula.startswith("="):
                formula = formula[1:]
            ET.SubElement(cell, f"{{{namespace}}}f").text = formula
            return
        value = edit.get("value")
        if value is None:
            return
        if isinstance(value, bool):
            cell.set("t", "b")
            ET.SubElement(cell, f"{{{namespace}}}v").text = "1" if value else "0"
        elif isinstance(value, int | float):
            ET.SubElement(cell, f"{{{namespace}}}v").text = str(value)
        else:
            cell.set("t", "inlineStr")
            inline = ET.SubElement(cell, f"{{{namespace}}}is")
            text = ET.SubElement(inline, f"{{{namespace}}}t")
            text.text = str(value)
            if str(value).strip() != str(value):
                text.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")

    def _edit_xlsx(
        self,
        source: Path,
        edits: Sequence[Mapping[str, Any]],
        sheet_name: str | None,
    ) -> bytes:
        spreadsheet_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        relationship_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        package_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
        ET.register_namespace("", spreadsheet_ns)
        ET.register_namespace("r", relationship_ns)
        expected_total, _ = self._zip_preflight(source)
        with zipfile.ZipFile(source) as archive:
            infos = archive.infolist()
            if len(infos) != expected_total:
                raise ValueError("spreadsheet ZIP member count changed during parsing")
            if any(item.flag_bits & 1 for item in infos):
                raise ValueError("encrypted spreadsheets are unsupported")
            if sum(item.file_size for item in infos) > MAX_ARCHIVE_BYTES * 3:
                raise ValueError("expanded spreadsheet exceeds size limit")
            by_name = {item.filename: item for item in infos}
            for required in ("xl/workbook.xml", "xl/_rels/workbook.xml.rels"):
                if required not in by_name or by_name[required].file_size > MAX_TEXT_BYTES * 10:
                    raise ValueError("invalid or excessive XLSX workbook metadata")
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            relation_targets = {
                str(item.attrib.get("Id")): str(item.attrib.get("Target"))
                for item in relationships.findall(f"{{{package_rel_ns}}}Relationship")
            }
            sheets = workbook.find(f"{{{spreadsheet_ns}}}sheets")
            if sheets is None or not list(sheets):
                raise ValueError("XLSX workbook contains no sheets")
            candidates = list(sheets)
            selected = (
                next((item for item in candidates if item.attrib.get("name") == sheet_name), None)
                if sheet_name is not None
                else candidates[0]
            )
            if selected is None:
                raise ValueError(f"unknown spreadsheet sheet {sheet_name!r}")
            relation_id = selected.attrib.get(f"{{{relationship_ns}}}id")
            relation_target = relation_targets.get(str(relation_id))
            if not relation_target:
                raise ValueError("XLSX sheet relationship is missing")
            sheet_path = posixpath.normpath(
                relation_target.lstrip("/")
                if relation_target.startswith("/xl/")
                else posixpath.join("xl", relation_target)
            )
            if not sheet_path.startswith("xl/") or sheet_path not in by_name:
                raise ValueError("XLSX sheet relationship escapes the workbook")
            if by_name[sheet_path].file_size > MAX_TEXT_BYTES * 20:
                raise ValueError("XLSX sheet exceeds XML size limit")
            worksheet = ET.fromstring(archive.read(sheet_path))
            sheet_data = worksheet.find(f"{{{spreadsheet_ns}}}sheetData")
            if sheet_data is None:
                sheet_data = ET.SubElement(worksheet, f"{{{spreadsheet_ns}}}sheetData")
            rows = {
                int(item.attrib["r"]): item
                for item in sheet_data.findall(f"{{{spreadsheet_ns}}}row")
                if item.attrib.get("r", "").isdigit()
            }
            for edit in edits:
                reference = str(edit["cell"]).upper()
                row_number, column_number = self._cell_coordinates(reference)
                row = rows.get(row_number)
                if row is None:
                    row = ET.Element(f"{{{spreadsheet_ns}}}row", {"r": str(row_number)})
                    insert_at = next(
                        (
                            index
                            for index, candidate in enumerate(list(sheet_data))
                            if int(candidate.attrib.get("r", "0")) > row_number
                        ),
                        len(sheet_data),
                    )
                    sheet_data.insert(insert_at, row)
                    rows[row_number] = row
                cells = {
                    str(item.attrib.get("r", "")).upper(): item
                    for item in row.findall(f"{{{spreadsheet_ns}}}c")
                }
                cell = cells.get(reference)
                if cell is None:
                    cell = ET.Element(f"{{{spreadsheet_ns}}}c", {"r": reference})
                    insert_at = next(
                        (
                            index
                            for index, candidate in enumerate(list(row))
                            if self._cell_coordinates(str(candidate.attrib.get("r", "A1")))[1]
                            > column_number
                        ),
                        len(row),
                    )
                    row.insert(insert_at, cell)
                self._xlsx_cell_value(cell, edit, spreadsheet_ns)
            calc = workbook.find(f"{{{spreadsheet_ns}}}calcPr")
            if calc is None:
                calc = ET.SubElement(workbook, f"{{{spreadsheet_ns}}}calcPr")
            calc.attrib.update({"calcMode": "auto", "fullCalcOnLoad": "1", "forceFullCalc": "1"})
            replacements = {
                sheet_path: ET.tostring(worksheet, encoding="utf-8", xml_declaration=True),
                "xl/workbook.xml": ET.tostring(workbook, encoding="utf-8", xml_declaration=True),
            }
            output = io.BytesIO()
            with zipfile.ZipFile(output, "w") as target:
                for info in infos:
                    target.writestr(info, replacements.get(info.filename, archive.read(info)))
            return output.getvalue()

    def spreadsheet_edit(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        source_relative = str(args["path"])
        source = self._regular_file(context.root, source_relative, MAX_ARCHIVE_BYTES)
        target_relative = str(args["target_path"])
        edits = [dict(item) for item in args["edits"]]
        suffix = source.suffix.casefold()
        if suffix == ".xlsx":
            payload = self._edit_xlsx(source, edits, args.get("sheet"))
            recalculation_required = any("formula" in item for item in edits)
        elif suffix in {".csv", ".tsv"}:
            delimiter = "\t" if suffix == ".tsv" else ","
            with source.open("r", encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.reader(stream, delimiter=delimiter))
            for edit in edits:
                row_number, column_number = self._cell_coordinates(str(edit["cell"]))
                while len(rows) < row_number:
                    rows.append([])
                while len(rows[row_number - 1]) < column_number:
                    rows[row_number - 1].append("")
                rows[row_number - 1][column_number - 1] = (
                    f"={str(edit['formula']).removeprefix('=')}"
                    if "formula" in edit
                    else ""
                    if edit.get("value") is None
                    else str(edit["value"])
                )
            output_stream = io.StringIO(newline="")
            csv.writer(output_stream, delimiter=delimiter).writerows(rows)
            payload = output_stream.getvalue().encode()
            recalculation_required = any("formula" in item for item in edits)
        else:
            raise ValueError("cell editing supports CSV, TSV, and XLSX workbooks")
        installed = context.workspace.write_bytes_atomic(
            context.root,
            target_relative,
            payload,
            overwrite=bool(args["overwrite"]),
            max_bytes=MAX_ARCHIVE_BYTES,
        )
        return context.result(
            {
                **installed,
                "source_path": source_relative,
                "sheet": args.get("sheet"),
                "edited_cells": [str(item["cell"]).upper() for item in edits],
                "recalculation_required": recalculation_required,
                "formula_evaluation": "deferred_to_spreadsheet_application",
            }
        )

    def _dataset_rows(
        self, context: NativeToolContext, relative: str, limit: int = 100_000
    ) -> tuple[list[str], list[dict[str, Any]]]:
        path = self._regular_file(context.root, relative, MAX_ARCHIVE_BYTES)
        if path.suffix.casefold() in {".csv", ".tsv", ".xlsx", ".xls", ".ods"}:
            return self._spreadsheet_rows(context, relative, limit)
        if path.suffix.casefold() not in {".json", ".jsonl"}:
            raise ValueError("dataset must be CSV, TSV, spreadsheet, JSON, or JSONL")
        if path.suffix.casefold() == ".jsonl":
            values = [
                json.loads(line)
                for _, line in zip(
                    range(limit), path.read_text(encoding="utf-8").splitlines(), strict=False
                )
                if line.strip()
            ]
        else:
            raw = json.loads(path.read_text(encoding="utf-8"))
            values = (
                raw
                if isinstance(raw, list)
                else raw.get("rows", [])
                if isinstance(raw, dict)
                else []
            )
            values = values[:limit]
        if not all(isinstance(item, dict) for item in values):
            raise ValueError("JSON dataset must contain an array of objects")
        columns = list(dict.fromkeys(str(key) for item in values for key in item))
        return columns, [{str(key): value for key, value in item.items()} for item in values]

    def data_profile(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        columns, rows = self._dataset_rows(
            context, str(args["path"]), int(args.get("limit", 100_000))
        )
        profiles = []
        for column in columns:
            values = [row.get(column) for row in rows]
            non_null = [value for value in values if value not in {None, ""}]
            numeric = [
                number for value in non_null if (number := self._coerce_number(value)) is not None
            ]
            profile: dict[str, Any] = {
                "column": column,
                "count": len(values),
                "null_count": len(values) - len(non_null),
                "distinct_count": len(
                    {json.dumps(value, sort_keys=True, default=str) for value in non_null}
                ),
                "samples": non_null[:5],
                "numeric_count": len(numeric),
            }
            if numeric:
                profile.update(
                    {
                        "minimum": min(numeric),
                        "maximum": max(numeric),
                        "mean": sum(numeric) / len(numeric),
                    }
                )
            profiles.append(profile)
        return context.result(
            {
                "path": str(args["path"]),
                "row_count": len(rows),
                "column_count": len(columns),
                "columns": profiles,
            }
        )

    def data_query(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        columns, rows = self._dataset_rows(context, str(args["path"]))
        sql = str(args["sql"]).strip()
        if not re.match(r"^(?:select|with)\b", sql, re.IGNORECASE) or ";" in sql.rstrip(";"):
            raise PolicyDenied("data.query accepts exactly one SELECT or WITH query")
        connection = sqlite3.connect(":memory:")
        try:
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_TEXT_BYTES)
            connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 100_000)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 200)
            connection.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 50)
            quoted = [f'"{column.replace(chr(34), chr(34) * 2)}"' for column in columns]
            connection.execute(
                f"CREATE TABLE data ({', '.join(item + ' TEXT' for item in quoted)})"
            )
            placeholders = ",".join("?" for _ in columns)
            connection.executemany(
                f"INSERT INTO data VALUES ({placeholders})",
                [
                    [
                        None if row.get(column) is None else str(row.get(column))
                        for column in columns
                    ]
                    for row in rows
                ],
            )
            connection.execute("PRAGMA query_only=ON")
            allowed_functions = {
                "abs",
                "avg",
                "coalesce",
                "count",
                "ifnull",
                "length",
                "lower",
                "ltrim",
                "max",
                "min",
                "nullif",
                "round",
                "rtrim",
                "sum",
                "total",
                "trim",
                "upper",
            }
            allowed_actions = {
                sqlite3.SQLITE_FUNCTION,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_RECURSIVE,
                sqlite3.SQLITE_SELECT,
            }

            def authorize(
                action: int,
                _argument_1: str | None,
                argument_2: str | None,
                _database: str | None,
                _source: str | None,
            ) -> int:
                if action not in allowed_actions:
                    return sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_FUNCTION and str(argument_2).casefold() not in (
                    allowed_functions
                ):
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            connection.set_authorizer(authorize)
            steps = 0

            def progress() -> int:
                nonlocal steps
                steps += 1
                return 1 if steps > 100_000 else 0

            connection.set_progress_handler(progress, 1_000)
            cursor = connection.execute(
                f"SELECT * FROM ({sql.rstrip(';')}) LIMIT ?", (int(args.get("limit", 100)),)
            )
            output_columns = [str(item[0]) for item in cursor.description or []]
            output_rows = [
                dict(zip(output_columns, item, strict=True)) for item in cursor.fetchall()
            ]
        except sqlite3.Error as exc:
            raise ValueError(f"dataset query failed: {exc}") from exc
        finally:
            connection.close()
        return context.result(
            {
                "columns": output_columns,
                "rows": output_rows,
                "row_count": len(output_rows),
                "source_rows": len(rows),
            }
        )

    def data_transform(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        columns, rows = self._dataset_rows(context, str(args["path"]))
        selected = [str(item) for item in args.get("columns", [])] or columns
        unknown = sorted(set(selected) - set(columns))
        if unknown:
            raise ValueError(f"unknown columns: {', '.join(unknown)}")
        rename = {str(key): str(value) for key, value in dict(args.get("rename", {})).items()}
        output_columns = [rename.get(column, column) for column in selected]
        if len(set(output_columns)) != len(output_columns):
            raise ValueError("renamed columns must be unique")
        transformed = [
            {rename.get(column, column): row.get(column) for column in selected}
            for row in rows
            if self._where_match(row, args.get("where"))
        ]
        if str(args["format"]) == "csv":
            installed = self._write_csv(
                context,
                str(args["target_path"]),
                output_columns,
                transformed,
                bool(args["overwrite"]),
            )
        else:
            content = json.dumps(transformed, indent=2, ensure_ascii=False).encode()
            installed = context.workspace.write_bytes_atomic(
                context.root,
                str(args["target_path"]),
                content,
                overwrite=bool(args["overwrite"]),
                max_bytes=MAX_ARCHIVE_BYTES,
            )
        return context.result(
            {
                **installed,
                "rows": len(transformed),
                "columns": output_columns,
                "format": str(args["format"]),
            }
        )

    def chart_render(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        columns, rows = self._dataset_rows(context, str(args["path"]), 10_000)
        x_column, y_column = str(args["x_column"]), str(args["y_column"])
        if x_column not in columns or y_column not in columns:
            raise ValueError("x_column and y_column must exist in the dataset")
        numeric_points: list[tuple[str, float]] = []
        for row in rows:
            number = self._coerce_number(row.get(y_column))
            if number is not None:
                numeric_points.append((str(row.get(x_column, "")), number))
        points = numeric_points
        if not points:
            raise ValueError("y_column has no numeric values")
        points = points[:200]
        values = [float(value) for _, value in points]
        minimum, maximum = min(0.0, min(values)), max(values)
        spread = maximum - minimum or 1.0
        width, height = 960, 540
        left, top, plot_width, plot_height = 80, 60, 820, 400
        title = html.escape(str(args.get("title", "")))
        kind = str(args["kind"])
        elements = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc"><title id="title">{title or "Data chart"}</title><desc id="desc">{html.escape(kind)} chart of {html.escape(y_column)} by {html.escape(x_column)}</desc><rect width="100%" height="100%" fill="#fffaf7"/><text x="{width / 2}" y="32" text-anchor="middle" font-family="system-ui" font-size="22" fill="#251716">{title}</text><line x1="{left}" y1="{top + plot_height}" x2="{left + plot_width}" y2="{top + plot_height}" stroke="#4d3230"/><line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_height}" stroke="#4d3230"/>'
        ]
        coordinates = []
        step = plot_width / max(1, len(points))
        for index, (label, value) in enumerate(points):
            x = left + (index + 0.5) * step
            y = top + (maximum - float(value)) / spread * plot_height
            coordinates.append((x, y))
            if kind == "bar":
                baseline = top + maximum / spread * plot_height
                elements.append(
                    f'<rect x="{x - step * 0.36:.2f}" y="{min(y, baseline):.2f}" width="{step * 0.72:.2f}" height="{abs(baseline - y):.2f}" rx="3" fill="#c33d3d"><title>{html.escape(label)}: {value:g}</title></rect>'
                )
            elif kind == "scatter":
                elements.append(
                    f'<circle cx="{x:.2f}" cy="{y:.2f}" r="5" fill="#c33d3d"><title>{html.escape(label)}: {value:g}</title></circle>'
                )
        if kind == "line":
            path_data = " ".join(
                ("M" if index == 0 else "L") + f" {x:.2f} {y:.2f}"
                for index, (x, y) in enumerate(coordinates)
            )
            elements.append(
                f'<path d="{path_data}" fill="none" stroke="#c33d3d" stroke-width="3"/>'
            )
            for (x, y), (label, value) in zip(coordinates, points, strict=True):
                elements.append(
                    f'<circle cx="{x:.2f}" cy="{y:.2f}" r="4" fill="#7f1d1d"><title>{html.escape(label)}: {value:g}</title></circle>'
                )
        elements.append(
            f'<text x="{left + plot_width / 2}" y="{height - 20}" text-anchor="middle" font-family="system-ui" font-size="14">{html.escape(x_column)}</text><text transform="translate(20 {top + plot_height / 2}) rotate(-90)" text-anchor="middle" font-family="system-ui" font-size="14">{html.escape(y_column)}</text></svg>'
        )
        content = "".join(elements).encode()
        installed = context.workspace.write_bytes_atomic(
            context.root,
            str(args["target_path"]),
            content,
            overwrite=bool(args["overwrite"]),
            max_bytes=MAX_ARTIFACT_BYTES,
        )
        return context.result(
            {**installed, "kind": kind, "points": len(points), "media_type": "image/svg+xml"}
        )

    def corpus_index(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        chunk_chars = int(args.get("chunk_chars", 2_000))
        chunks = []
        for relative in args["paths"]:
            extracted = self._extract_document(context, str(relative), max_chars=2_000_000)
            text = str(extracted["text"])
            for start in range(0, len(text), chunk_chars):
                chunk = text[start : start + chunk_chars]
                chunks.append(
                    {
                        "source_path": str(relative),
                        "start_char": start,
                        "end_char": start + len(chunk),
                        "text": chunk,
                    }
                )
                if len(chunks) > 20_000:
                    raise ValueError("corpus exceeds 20,000 chunk limit")
        payload = {
            "schema_version": 1,
            "name": str(args["index_name"]),
            "created_at": iso_now(),
            "chunk_chars": chunk_chars,
            "chunks": chunks,
        }
        relative_path = f".harness/corpora/{args['index_name']}.json"
        installed = context.workspace.write_bytes_atomic(
            context.root,
            relative_path,
            json.dumps(payload, ensure_ascii=False).encode(),
            overwrite=True,
            max_bytes=MAX_ARCHIVE_BYTES,
        )
        return context.result(
            {
                **installed,
                "index_name": str(args["index_name"]),
                "chunks": len(chunks),
                "sources": len(args["paths"]),
            }
        )

    def corpus_search(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        relative = f".harness/corpora/{args['index_name']}.json"
        path = self._regular_file(context.root, relative, MAX_ARCHIVE_BYTES)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != 1:
            raise ValueError("unsupported corpus index schema")
        terms = re.findall(r"[\w'-]+", str(args["query"]).casefold())
        if not terms:
            raise ValueError("query must contain searchable terms")
        ranked = []
        for chunk in payload.get("chunks", []):
            folded = str(chunk.get("text", "")).casefold()
            score = sum(folded.count(term) * (1.0 + math.log2(max(2, len(term)))) for term in terms)
            if score:
                ranked.append({**chunk, "score": round(score, 6)})
        ranked.sort(
            key=lambda item: (
                -float(item["score"]),
                str(item["source_path"]),
                int(item["start_char"]),
            )
        )
        limit = int(args.get("limit", 20))
        return context.result(
            {
                "index_name": str(args["index_name"]),
                "matches": ranked[:limit],
                "match_count": len(ranked),
                "truncated": len(ranked) > limit,
            }
        )

    def experiment_run(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        self._require_development_host_execution("experiment.run")
        started_at = iso_now()
        started = time.perf_counter()
        outcome = self.quality_run(
            context,
            {
                "check": args["check"],
                "paths": args.get("paths", []),
                "timeout_seconds": args.get("timeout_seconds", 120),
            },
        )["result"]
        duration_ms = int((time.perf_counter() - started) * 1000)
        experiment_id = (
            "experiment_"
            + hashlib.sha256(f"{context.envelope.tool_call_id}:{started_at}".encode()).hexdigest()[
                :20
            ]
        )
        revision_result = self._run_command(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "rev-parse",
                "HEAD",
            ],
            context.root,
            timeout=10,
        )
        record = {
            "schema_version": 1,
            "id": experiment_id,
            "name": str(args["name"]),
            "started_at": started_at,
            "completed_at": iso_now(),
            "duration_ms": duration_ms,
            "check": str(args["check"]),
            "paths": [str(item) for item in args.get("paths", [])],
            "metadata": dict(args.get("metadata", {})),
            "git_revision": (
                str(revision_result["stdout"]).strip()
                if revision_result["exit_code"] == 0
                else None
            ),
            "outcome": outcome,
        }
        relative = f".harness/experiments/{experiment_id}.json"
        context.workspace.write_bytes_atomic(
            context.root,
            relative,
            json.dumps(record, ensure_ascii=False, sort_keys=True).encode(),
            overwrite=False,
            max_bytes=MAX_TEXT_BYTES,
        )
        return context.result({**record, "record_path": relative})

    def _experiment_record(self, context: NativeToolContext, experiment_id: str) -> dict[str, Any]:
        if re.fullmatch(r"experiment_[0-9a-f]{20}", experiment_id) is None:
            raise ValueError("invalid experiment identifier")
        path = self._regular_file(
            context.root,
            f".harness/experiments/{experiment_id}.json",
            MAX_TEXT_BYTES,
        )
        value = json.loads(path.read_text(encoding="utf-8"))
        if value.get("id") != experiment_id or value.get("schema_version") != 1:
            raise ValueError("experiment record failed integrity validation")
        return dict(value)

    def experiment_compare(
        self, context: NativeToolContext, args: dict[str, Any]
    ) -> dict[str, Any]:
        left = self._experiment_record(context, str(args["left_experiment_id"]))
        right = self._experiment_record(context, str(args["right_experiment_id"]))
        left_outcome, right_outcome = dict(left["outcome"]), dict(right["outcome"])
        return context.result(
            {
                "left": left,
                "right": right,
                "comparison": {
                    "same_check": left["check"] == right["check"],
                    "same_revision": left.get("git_revision") == right.get("git_revision"),
                    "success_changed": left_outcome.get("succeeded")
                    != right_outcome.get("succeeded"),
                    "exit_code_delta": (
                        int(right_outcome.get("exit_code") or 0)
                        - int(left_outcome.get("exit_code") or 0)
                    ),
                    "duration_ms_delta": int(right["duration_ms"]) - int(left["duration_ms"]),
                    "stdout_changed": hashlib.sha256(
                        str(left_outcome.get("stdout", "")).encode()
                    ).digest()
                    != hashlib.sha256(str(right_outcome.get("stdout", "")).encode()).digest(),
                    "stderr_changed": hashlib.sha256(
                        str(left_outcome.get("stderr", "")).encode()
                    ).digest()
                    != hashlib.sha256(str(right_outcome.get("stderr", "")).encode()).digest(),
                },
            }
        )

    def secrets_list_refs(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        raw_grants = context.envelope.metadata.get("effective_grants")
        granted_connection_ids = {
            str(item)
            for item in (
                raw_grants.get("connection_ids", []) if isinstance(raw_grants, dict) else []
            )
        }
        requested = args.get("connection_id")
        if requested is not None and str(requested) not in granted_connection_ids:
            raise PolicyDenied("connection is outside the caller's explicit grants")
        connections = []
        for item in context.store.list_tool_connections(context.envelope.workspace_id):
            if item.id not in granted_connection_ids:
                continue
            if requested is not None and item.id != str(requested):
                continue
            connections.append(
                {
                    "connection_id": item.id,
                    "connection_name": item.name,
                    "provider": item.provider,
                    "enabled": item.enabled,
                    "refs": [
                        {
                            "ref": name,
                            "configured": name in item.configured_secret_names,
                        }
                        for name in sorted(item.secret_names)
                    ],
                }
            )
        return context.result(
            {
                "connections": connections,
                "connection_grants": sorted(granted_connection_ids),
                "values_exposed": False,
            }
        )

    def _run_podman(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: int,
    ) -> dict[str, Any]:
        binary = self._require_container_control()
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if runtime_dir:
            environment["XDG_RUNTIME_DIR"] = runtime_dir
        result = self._run_bounded_process(
            [binary, *argv],
            cwd=cwd,
            environment=environment,
            timeout=timeout,
        )
        result["argv"] = ["podman", *argv]
        return result

    @classmethod
    def _container_reference(cls, value: str) -> str:
        if (
            cls.CONTAINER_REFERENCE.fullmatch(value) is None
            or any(ord(character) < 33 or ord(character) == 127 for character in value)
            or value.casefold().startswith(cls.CONTAINER_TRANSPORT_PREFIXES)
        ):
            raise ValueError("container image/tag must be a plain local reference")
        return value

    def container_inspect(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        image = self._container_reference(str(args["image"]))
        result = self._run_podman(
            ["image", "inspect", "--type", "image", "--", image],
            cwd=context.root,
            timeout=30,
        )
        if result["exit_code"] != 0:
            raise ValueError(str(result["stderr"] or "container image is unavailable"))
        values = json.loads(str(result["stdout"]))
        if not isinstance(values, list) or not values or not isinstance(values[0], dict):
            raise ValueError("podman returned invalid image metadata")
        value = values[0]
        raw_config = value.get("Config")
        config: dict[str, Any] = dict(raw_config) if isinstance(raw_config, dict) else {}
        raw_labels = config.get("Labels")
        label_keys = (
            sorted(str(item) for item in raw_labels) if isinstance(raw_labels, dict) else []
        )
        # Deliberately omit Config.Env, graph-driver paths, history commands, and raw
        # annotations/label values: images sometimes bake credentials or host storage
        # details there.
        return context.result(
            {
                "id": value.get("Id"),
                "repo_tags": value.get("RepoTags") or [],
                "repo_digests": value.get("RepoDigests") or [],
                "created": value.get("Created"),
                "architecture": value.get("Architecture"),
                "os": value.get("Os"),
                "size_bytes": value.get("Size"),
                "config": {
                    "entrypoint": config.get("Entrypoint"),
                    "command": config.get("Cmd"),
                    "user": config.get("User"),
                    "working_dir": config.get("WorkingDir"),
                    "label_keys": label_keys,
                },
                "environment_exposed": False,
            }
        )

    def container_build(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        context_path = self._safe_path(context.root, str(args.get("context_path", ".")))
        if not context_path.is_dir() or context_path.is_symlink():
            raise ValueError("container build context must be a regular workspace directory")
        containerfile = self._regular_file(
            context.root, str(args.get("containerfile", "Containerfile")), MAX_TEXT_BYTES
        )
        try:
            relative_containerfile = containerfile.relative_to(context_path)
        except ValueError as exc:
            raise PolicyDenied("containerfile must be inside the selected build context") from exc
        tag = self._container_reference(str(args["tag"]))
        argv = [
            "build",
            "--network=none",
            "--pull=never",
            "--layers=false",
            "--jobs=1",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--hooks-dir=/dev/null",
            "--tag",
            tag,
            "--file",
            str(relative_containerfile),
            ".",
        ]
        result = self._run_podman(
            argv,
            cwd=context_path,
            timeout=int(args.get("timeout_seconds", 300)),
        )
        if result["exit_code"] != 0:
            raise ValueError(str(result["stderr"] or result["stdout"]))
        inspected = self._run_podman(
            [
                "image",
                "inspect",
                "--type",
                "image",
                "--format",
                "{{.Id}}",
                "--",
                tag,
            ],
            cwd=context.root,
            timeout=30,
        )
        if inspected["exit_code"] != 0:
            raise ValueError("container build completed but the local image is unavailable")
        return context.result(
            {
                "tag": tag,
                "image_id": str(inspected["stdout"]).strip(),
                "network": "none",
                "pulled": False,
                "output": result["stdout"],
            }
        )

    def container_test(self, context: NativeToolContext, args: dict[str, Any]) -> dict[str, Any]:
        image = self._container_reference(str(args["image"]))
        command = [str(item) for item in args["command"]]
        argv = [
            "run",
            "--rm",
            "--pull=never",
            "--read-only",
            "--network=none",
            "--cap-drop=all",
            "--security-opt=no-new-privileges",
            "--hooks-dir=/dev/null",
            "--pids-limit=128",
            "--memory=1024m",
            "--memory-swap=1024m",
            "--cpus=1",
            "--user=65534:65534",
            "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=128m",
            "--tmpfs=/run:rw,nosuid,nodev,noexec,size=16m",
            "--",
            image,
            *command,
        ]
        result = self._run_podman(
            argv,
            cwd=context.root,
            timeout=int(args.get("timeout_seconds", 120)),
        )
        return context.result(
            {
                "image": image,
                "command": command,
                "exit_code": result["exit_code"],
                "stdout": result["stdout"],
                "stderr": result["stderr"],
                "succeeded": result["exit_code"] == 0,
                "network": "none",
            }
        )


__all__ = ["NativeToolDispatcher"]


def _cancel_agent_atomically(
    context: NativeToolContext, agent: Any, args: dict[str, Any]
) -> tuple[Any, Any]:
    """Transition the agent and append its cancellation event in one commit.

    Returned as a pair rather than assigned to an outer optional, which is what
    made the previous ``assert event is not None`` necessary; an assert is
    stripped under ``python -O``, so the narrowing is now structural.
    """

    with context.store.unit_of_work():
        updated = context.store.update_agent_state(
            agent.id, AgentState.CANCELLED, expected_version=agent.version
        )
        event = context.factory.journal.append_sync(
            EventAppend(
                event_kind="agent.instance_cancelled",
                workspace_id=context.envelope.workspace_id,
                run_id=context.envelope.run_id,
                agent_instance_id=agent.id,
                aggregate=AggregateRef(type="agent_instance", id=agent.id),
                actor=Actor(type="agent", id=context.envelope.agent_instance_id),
                payload={
                    "reason": str(args.get("reason", "cancelled by orchestrating agent")),
                    "requested_by": context.envelope.agent_instance_id,
                },
                correlation_id=context.envelope.correlation_id,
                causation_id=context.tool_call_causation(),
            )
        )
    return updated, event
