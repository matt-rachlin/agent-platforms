"""Hardened, bounded Git projections for operator-managed workspaces.

This module is an internal adapter, not a generic command runner.  Public callers use
``read_status`` and ``read_diff``; their argv shapes are fixed here.  The lower-level
helpers are shared with the governed Git workspace service and native Git tools so
repository-controlled hooks, filters, merge drivers, attributes, pagers, and
configuration are rejected consistently.  Both primary repositories and linked Git
worktrees are supported, but only after their metadata relationship is validated.
"""

from __future__ import annotations

import contextlib
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from punty.domain import WorkspaceState
from punty.errors import PolicyDenied
from punty.workspace.manager import WorkspaceManager

MAX_GIT_CONFIG_BYTES = 2_000_000
MAX_GIT_SCAN_ENTRIES = 20_000
MAX_GIT_ATTRIBUTE_FILES = 2_000
MAX_STATUS_BYTES = 2_000_000
MAX_STATUS_ENTRIES = 10_000
MAX_DIFF_BYTES = 2_000_000
MAX_GIT_STDERR_BYTES = 64 * 1024
GIT_READ_TIMEOUT_SECONDS = 10
GIT_WRITE_TIMEOUT_SECONDS = 30


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


GitStatusKind = Literal["ordinary", "rename_or_copy", "unmerged", "untracked"]


class GitBranchView(StrictModel):
    head: str | None = None
    oid: str | None = None
    upstream: str | None = None
    ahead: int = Field(default=0, ge=0)
    behind: int = Field(default=0, ge=0)
    detached: bool = False
    unborn: bool = False


class GitStatusEntryView(StrictModel):
    path: str
    original_path: str | None = None
    kind: GitStatusKind
    index_status: str = Field(min_length=1, max_length=1)
    worktree_status: str = Field(min_length=1, max_length=1)
    submodule: str | None = None
    rename_score: str | None = None


class WorkspaceGitStatusView(StrictModel):
    workspace_id: str
    workspace_state: WorkspaceState
    repository: bool
    clean: bool
    branch: GitBranchView | None = None
    entries: list[GitStatusEntryView] = Field(default_factory=list)
    truncated: bool = False


class WorkspaceGitDiffView(StrictModel):
    workspace_id: str
    workspace_state: WorkspaceState
    repository: bool
    diff: str
    staged: bool
    path: str | None = None
    context_lines: int = Field(ge=0, le=20)
    truncated: bool = False
    output_bytes: int = Field(ge=0)


class GitReadError(RuntimeError):
    """A fixed Git read failed without granting a command surface."""


class GitReadUnavailable(GitReadError):
    """The host has no Git executable in its operator-controlled PATH."""


class GitReadTimeout(GitReadError):
    """A fixed Git read exceeded its deadline and its process group was killed."""


@dataclass(frozen=True, slots=True)
class HardenedGitResult:
    exit_code: int
    stdout: str
    stderr: str
    stdout_bytes: int
    stdout_truncated: bool
    stderr_truncated: bool


@dataclass(frozen=True, slots=True)
class GitRepositoryLayout:
    """Canonical, validated repository paths for a primary or linked worktree."""

    worktree_root: Path
    git_dir: Path
    common_git_dir: Path
    primary: bool


def _read_regular_nofollow(path: Path, max_bytes: int, *, label: str) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise PolicyDenied(f"{label} is missing, linked, or unreadable") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > max_bytes:
            raise PolicyDenied(f"{label} is not a bounded regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            content = source.read(max_bytes + 1)
    finally:
        os.close(descriptor)
    if len(content) > max_bytes:
        raise PolicyDenied(f"{label} exceeds the {max_bytes} byte limit")
    return content.decode("utf-8", errors="replace")


def _attribute_files(root: Path) -> list[Path]:
    pending = [root]
    found: list[Path] = []
    entries_seen = 0
    while pending:
        directory = pending.pop()
        try:
            iterator = os.scandir(directory)
        except OSError as exc:
            raise PolicyDenied("Git repository tree cannot be inspected safely") from exc
        with iterator:
            for entry in iterator:
                entries_seen += 1
                if entries_seen > MAX_GIT_SCAN_ENTRIES:
                    raise PolicyDenied(
                        f"Git repository inspection exceeds {MAX_GIT_SCAN_ENTRIES} entries"
                    )
                try:
                    metadata = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise PolicyDenied("Git repository tree changed during inspection") from exc
                candidate = Path(entry.path)
                if entry.name == ".git":
                    continue
                if entry.name == ".gitattributes":
                    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
                        raise PolicyDenied("Git attribute files must be regular and unlinked")
                    found.append(candidate)
                    if len(found) > MAX_GIT_ATTRIBUTE_FILES:
                        raise PolicyDenied(
                            f"Git repository exceeds {MAX_GIT_ATTRIBUTE_FILES} attribute files"
                        )
                    continue
                if stat.S_ISDIR(metadata.st_mode) and not stat.S_ISLNK(metadata.st_mode):
                    pending.append(candidate)
    return found


def _resolve_git_file(root: Path, git_file: Path) -> tuple[Path, Path]:
    content = _read_regular_nofollow(
        git_file,
        16 * 1024,
        label="Git worktree pointer",
    )
    match = re.fullmatch(r"gitdir:\s*([^\r\n]+)\r?\n?", content)
    if match is None:
        raise PolicyDenied("linked worktree .git file is malformed")
    raw_git_dir = Path(match.group(1))
    candidate = raw_git_dir if raw_git_dir.is_absolute() else root / raw_git_dir
    try:
        git_dir = candidate.resolve(strict=True)
        metadata = git_dir.lstat()
    except OSError as exc:
        raise PolicyDenied("linked worktree Git directory is missing or unreadable") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        raise PolicyDenied("linked worktree Git directory must be a real directory")

    common_pointer = git_dir / "commondir"
    common_raw = _read_regular_nofollow(
        common_pointer,
        16 * 1024,
        label="Git common-directory pointer",
    ).strip()
    if not common_raw or "\x00" in common_raw:
        raise PolicyDenied("Git common-directory pointer is malformed")
    common_candidate = Path(common_raw)
    if not common_candidate.is_absolute():
        common_candidate = git_dir / common_candidate
    try:
        common_git_dir = common_candidate.resolve(strict=True)
        common_metadata = common_git_dir.lstat()
    except OSError as exc:
        raise PolicyDenied("Git common directory is missing or unreadable") from exc
    if stat.S_ISLNK(common_metadata.st_mode) or not stat.S_ISDIR(common_metadata.st_mode):
        raise PolicyDenied("Git common directory must be a real directory")

    expected_admin_parent = (common_git_dir / "worktrees").resolve(strict=True)
    if git_dir.parent != expected_admin_parent:
        raise PolicyDenied("linked worktree metadata is not owned by the declared repository")

    backlink_raw = _read_regular_nofollow(
        git_dir / "gitdir",
        16 * 1024,
        label="Git worktree backlink",
    ).strip()
    if not backlink_raw or "\x00" in backlink_raw:
        raise PolicyDenied("Git worktree backlink is malformed")
    backlink = Path(backlink_raw)
    if not backlink.is_absolute():
        backlink = git_dir / backlink
    try:
        resolved_backlink = backlink.resolve(strict=True)
        resolved_git_file = git_file.resolve(strict=True)
    except OSError as exc:
        raise PolicyDenied("Git worktree backlink is missing or unreadable") from exc
    if resolved_backlink != resolved_git_file:
        raise PolicyDenied("Git worktree backlink does not identify this workspace")
    return git_dir, common_git_dir


def discover_git_repository(root: Path) -> GitRepositoryLayout | None:
    """Validate repository-controlled execution surfaces, or report no repository.

    Absence of ``.git`` is a normal read-projection state. Malformed or
    command-capable repositories are policy failures rather than "not a repository".
    A linked worktree is accepted only when its pointer, common-directory pointer,
    administrative-directory ownership, and backlink all agree.
    """

    root = root.resolve()
    git_entry = root / ".git"
    try:
        git_metadata = git_entry.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(git_metadata.st_mode):
        raise PolicyDenied("Git metadata may not be a symbolic link")
    if stat.S_ISDIR(git_metadata.st_mode):
        git_dir = git_entry.resolve(strict=True)
        common_git_dir = git_dir
        primary = True
    elif stat.S_ISREG(git_metadata.st_mode):
        git_dir, common_git_dir = _resolve_git_file(root, git_entry)
        primary = False
    else:
        raise PolicyDenied("Git metadata must be a directory or linked-worktree pointer")

    config = common_git_dir / "config"
    folded_config = (
        _read_regular_nofollow(
            config,
            MAX_GIT_CONFIG_BYTES,
            label="Git repository config",
        )
        .lstrip("\ufeff")
        .casefold()
    )
    dangerous_sections = re.compile(
        r"(?m)^\s*\[(?:include|includeif|filter|diff|merge|url|credential|http)"
        r"(?:\s|\.|\])"
    )
    dangerous_core = re.compile(
        r"(?mi)^\s*(?:hookspath|fsmonitor|attributesfile|worktree|sshcommand|"
        r"gitproxy|askpass|editor)\s*="
    )
    dangerous_network_setting = re.compile(
        r"(?mi)^\s*(?:proxy|uploadpack|receivepack|vcs|serveroption)\s*="
    )
    if (
        dangerous_sections.search(folded_config)
        or dangerous_core.search(folded_config)
        or dangerous_network_setting.search(folded_config)
    ):
        raise PolicyDenied("repository config contains command-capable or network-routing settings")

    forbidden_paths = {
        common_git_dir / "config.worktree",
        common_git_dir / "objects" / "info" / "alternates",
        git_dir / "config.worktree",
    }
    for forbidden in forbidden_paths:
        try:
            forbidden.lstat()
        except FileNotFoundError:
            continue
        raise PolicyDenied("repository worktree overrides and alternate object stores are refused")

    attribute_files = _attribute_files(root)
    info_attributes = common_git_dir / "info" / "attributes"
    try:
        info_metadata = info_attributes.lstat()
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(info_metadata.st_mode) or not stat.S_ISREG(info_metadata.st_mode):
            raise PolicyDenied("Git info attributes must be regular and unlinked")
        attribute_files.append(info_attributes)
        if len(attribute_files) > MAX_GIT_ATTRIBUTE_FILES:
            raise PolicyDenied(f"Git repository exceeds {MAX_GIT_ATTRIBUTE_FILES} attribute files")

    dangerous_attribute = re.compile(
        r"(?mi)(?:^|\s)(?:[-!])?(?:filter|diff|merge|working-tree-encoding)(?:=|\s|$)"
    )
    for candidate in attribute_files:
        content = _read_regular_nofollow(
            candidate,
            MAX_GIT_CONFIG_BYTES,
            label="Git attribute file",
        )
        if dangerous_attribute.search(content):
            raise PolicyDenied(
                "repository attributes contain command-capable filter or diff drivers"
            )
    return GitRepositoryLayout(
        worktree_root=root,
        git_dir=git_dir,
        common_git_dir=common_git_dir,
        primary=primary,
    )


def inspect_git_repository(root: Path) -> bool:
    """Compatibility predicate backed by full repository discovery and validation."""

    return discover_git_repository(root) is not None


def require_git_repository(root: Path) -> GitRepositoryLayout:
    layout = discover_git_repository(root)
    if layout is None:
        raise PolicyDenied("Git tools require an initialized repository or linked worktree")
    return layout


def _base_git_environment(root: Path, *, read_only: bool) -> dict[str, str]:
    root = root.resolve()
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root),
        "XDG_CONFIG_HOME": os.devnull,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": os.devnull,
        "GIT_SSH_COMMAND": "/bin/false",
        "GIT_PROTOCOL_FROM_USER": "0",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_PAGER": "cat",
    }
    if read_only:
        environment["GIT_OPTIONAL_LOCKS"] = "0"
    return environment


def hardened_git_environment(root: Path, *, read_only: bool) -> dict[str, str]:
    layout = require_git_repository(root)
    environment = _base_git_environment(root, read_only=read_only)
    environment["GIT_DIR"] = str(layout.git_dir)
    environment["GIT_COMMON_DIR"] = str(layout.common_git_dir)
    environment["GIT_WORK_TREE"] = str(layout.worktree_root)
    return environment


def hardened_git_argv(
    git_binary: str,
    argv: Sequence[str],
    *,
    read_only: bool,
) -> list[str]:
    command = [git_binary, "--no-pager"]
    if read_only:
        command.append("--no-optional-locks")
    command.extend(
        [
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.pager=cat",
            "-c",
            "interactive.diffFilter=",
            "-c",
            "diff.external=",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "submodule.recurse=false",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "tag.gpgSign=false",
            "-c",
            "merge.autoEdit=no",
            *argv,
        ]
    )
    return command


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        with contextlib.suppress(ProcessLookupError):
            process.kill()


def _decode_json_text(content: bytearray, max_bytes: int) -> tuple[str, bool]:
    """Decode hostile bytes while retaining the response's UTF-8 byte ceiling."""

    text = bytes(content).decode("utf-8", errors="replace")
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    bounded = encoded[:max_bytes]
    while bounded and (bounded[-1] & 0b1100_0000) == 0b1000_0000:
        bounded = bounded[:-1]
    return bounded.decode("utf-8", errors="ignore"), True


def run_hardened_git(
    root: Path,
    argv: Sequence[str],
    *,
    read_only: bool,
    timeout_seconds: int,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
) -> HardenedGitResult:
    """Run trusted-internal Git argv with bounded pipes and a clean environment."""

    require_git_repository(root)
    git_binary = shutil.which("git", path=os.environ.get("PATH", "/usr/bin:/bin"))
    if git_binary is None:
        raise GitReadUnavailable("Git is unavailable on this host")
    command = hardened_git_argv(git_binary, argv, read_only=read_only)
    process = subprocess.Popen(
        command,
        cwd=root,
        env=hardened_git_environment(root, read_only=read_only),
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
    limits = {"stdout": max_stdout_bytes, "stderr": max_stderr_bytes}
    truncated = {"stdout": False, "stderr": False}
    deadline = time.monotonic() + timeout_seconds
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_process_group(process)
                process.wait(timeout=2)
                raise GitReadTimeout(f"Git read exceeded the {timeout_seconds} second timeout")
            for key, _ in selector.select(timeout=min(0.1, remaining)):
                chunk = os.read(key.fd, 65_536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                stream = str(key.data)
                capacity = limits[stream] - len(buffers[stream])
                if capacity > 0:
                    buffers[stream].extend(chunk[:capacity])
                if len(chunk) > capacity:
                    truncated[stream] = True
                    _terminate_process_group(process)
        return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
    finally:
        selector.close()
        process.stdout.close()
        process.stderr.close()

    stdout, stdout_decode_truncated = _decode_json_text(buffers["stdout"], max_stdout_bytes)
    stderr, stderr_decode_truncated = _decode_json_text(buffers["stderr"], max_stderr_bytes)
    return HardenedGitResult(
        exit_code=return_code,
        stdout=stdout,
        stderr=stderr,
        stdout_bytes=len(stdout.encode("utf-8")),
        stdout_truncated=truncated["stdout"] or stdout_decode_truncated,
        stderr_truncated=truncated["stderr"] or stderr_decode_truncated,
    )


def initialize_hardened_git(root: Path, *, initial_branch: str) -> HardenedGitResult:
    """Initialize one repository with a fixed command shape and no credential surface."""

    root = root.resolve(strict=True)
    if discover_git_repository(root) is not None:
        raise PolicyDenied("workspace already contains Git metadata")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._/-]{0,253}[A-Za-z0-9])?", initial_branch):
        raise PolicyDenied("default branch name is outside the managed branch policy")
    if any(token in initial_branch for token in ("..", "//", "@{")) or initial_branch.endswith(
        ".lock"
    ):
        raise PolicyDenied("default branch name is outside the managed branch policy")
    git_binary = shutil.which("git", path=os.environ.get("PATH", "/usr/bin:/bin"))
    if git_binary is None:
        raise GitReadUnavailable("Git is unavailable on this host")
    command = hardened_git_argv(
        git_binary,
        ["init", f"--initial-branch={initial_branch}", "."],
        read_only=False,
    )
    try:
        process = subprocess.run(
            command,
            cwd=root,
            env=_base_git_environment(root, read_only=False),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GIT_WRITE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitReadTimeout(
            f"Git initialization exceeded the {GIT_WRITE_TIMEOUT_SECONDS} second timeout"
        ) from exc
    stdout, stdout_truncated = _decode_json_text(
        bytearray(process.stdout[:MAX_GIT_STDERR_BYTES]), MAX_GIT_STDERR_BYTES
    )
    stderr, stderr_truncated = _decode_json_text(
        bytearray(process.stderr[:MAX_GIT_STDERR_BYTES]), MAX_GIT_STDERR_BYTES
    )
    return HardenedGitResult(
        exit_code=process.returncode,
        stdout=stdout,
        stderr=stderr,
        stdout_bytes=len(stdout.encode("utf-8")),
        stdout_truncated=stdout_truncated or len(process.stdout) > MAX_GIT_STDERR_BYTES,
        stderr_truncated=stderr_truncated or len(process.stderr) > MAX_GIT_STDERR_BYTES,
    )


def _git_failure(result: HardenedGitResult, root: Path) -> GitReadError:
    detail = (result.stderr or result.stdout or "Git read failed").replace(str(root), "<workspace>")
    detail = " ".join(detail.replace("\x00", " ").split())[:1_000]
    return GitReadError(detail or "Git read failed")


def _normalize_path(root: Path, path: str | None) -> str | None:
    if path is None:
        return None
    if "\x00" in path:
        raise ValueError("Git path may not contain NUL")
    relative = Path(path)
    if path == ".":
        return path
    if relative.is_absolute() or not relative.parts or any(part == ".." for part in relative.parts):
        raise PolicyDenied("Git path must be relative and may not contain '..'")
    if ".git" in relative.parts:
        raise PolicyDenied("Git metadata is outside the workspace file projection")
    WorkspaceManager.resolve_under(root, relative)
    return relative.as_posix()


def _parse_status(
    output: str,
    *,
    process_truncated: bool,
) -> tuple[GitBranchView | None, list[GitStatusEntryView], bool]:
    head: str | None = None
    oid: str | None = None
    upstream: str | None = None
    ahead = 0
    behind = 0
    detached = False
    unborn = False
    entries: list[GitStatusEntryView] = []
    parse_truncated = process_truncated
    records = output.split("\x00")
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if not record:
            continue
        if record.startswith("# branch.oid "):
            value = record.removeprefix("# branch.oid ")
            unborn = value == "(initial)"
            oid = None if unborn else value
            continue
        if record.startswith("# branch.head "):
            value = record.removeprefix("# branch.head ")
            detached = value == "(detached)"
            head = None if detached else value
            continue
        if record.startswith("# branch.upstream "):
            upstream = record.removeprefix("# branch.upstream ")
            continue
        if record.startswith("# branch.ab "):
            match = re.fullmatch(r"\+(\d+) -(\d+)", record.removeprefix("# branch.ab "))
            if match is None:
                parse_truncated = True
            else:
                ahead, behind = (int(value) for value in match.groups())
            continue
        if len(entries) >= MAX_STATUS_ENTRIES:
            parse_truncated = True
            continue

        if record.startswith("? "):
            entries.append(
                GitStatusEntryView(
                    path=record[2:],
                    kind="untracked",
                    index_status="?",
                    worktree_status="?",
                )
            )
            continue
        if record.startswith("1 "):
            fields = record.split(" ", 8)
            if len(fields) != 9 or len(fields[1]) != 2:
                parse_truncated = True
                continue
            entries.append(
                GitStatusEntryView(
                    path=fields[8],
                    kind="ordinary",
                    index_status=fields[1][0],
                    worktree_status=fields[1][1],
                    submodule=fields[2],
                )
            )
            continue
        if record.startswith("2 "):
            fields = record.split(" ", 9)
            if len(fields) != 10 or len(fields[1]) != 2 or index >= len(records):
                parse_truncated = True
                continue
            original_path = records[index]
            index += 1
            entries.append(
                GitStatusEntryView(
                    path=fields[9],
                    original_path=original_path,
                    kind="rename_or_copy",
                    index_status=fields[1][0],
                    worktree_status=fields[1][1],
                    submodule=fields[2],
                    rename_score=fields[8],
                )
            )
            continue
        if record.startswith("u "):
            fields = record.split(" ", 10)
            if len(fields) != 11 or len(fields[1]) != 2:
                parse_truncated = True
                continue
            entries.append(
                GitStatusEntryView(
                    path=fields[10],
                    kind="unmerged",
                    index_status=fields[1][0],
                    worktree_status=fields[1][1],
                    submodule=fields[2],
                )
            )
            continue
        parse_truncated = True

    has_branch = any((head is not None, oid is not None, upstream is not None, detached, unborn))
    branch = (
        GitBranchView(
            head=head,
            oid=oid,
            upstream=upstream,
            ahead=ahead,
            behind=behind,
            detached=detached,
            unborn=unborn,
        )
        if has_branch
        else None
    )
    return branch, entries, parse_truncated


def read_status(
    root: Path,
    *,
    workspace_id: str,
    workspace_state: WorkspaceState,
) -> WorkspaceGitStatusView:
    if not inspect_git_repository(root):
        return WorkspaceGitStatusView(
            workspace_id=workspace_id,
            workspace_state=workspace_state,
            repository=False,
            clean=True,
        )
    result = run_hardened_git(
        root,
        [
            "status",
            "--porcelain=v2",
            "-z",
            "--branch",
            "--untracked-files=normal",
            "--ignore-submodules=all",
        ],
        read_only=True,
        timeout_seconds=GIT_READ_TIMEOUT_SECONDS,
        max_stdout_bytes=MAX_STATUS_BYTES,
        max_stderr_bytes=MAX_GIT_STDERR_BYTES,
    )
    if result.stderr_truncated or (result.exit_code != 0 and not result.stdout_truncated):
        raise _git_failure(result, root)
    branch, entries, truncated = _parse_status(
        result.stdout,
        process_truncated=result.stdout_truncated,
    )
    return WorkspaceGitStatusView(
        workspace_id=workspace_id,
        workspace_state=workspace_state,
        repository=True,
        clean=not entries and not truncated,
        branch=branch,
        entries=entries,
        truncated=truncated,
    )


def read_diff(
    root: Path,
    *,
    workspace_id: str,
    workspace_state: WorkspaceState,
    staged: bool,
    path: str | None,
    context_lines: int,
) -> WorkspaceGitDiffView:
    normalized_path = _normalize_path(root, path)
    if not inspect_git_repository(root):
        return WorkspaceGitDiffView(
            workspace_id=workspace_id,
            workspace_state=workspace_state,
            repository=False,
            diff="",
            staged=staged,
            path=normalized_path,
            context_lines=context_lines,
            output_bytes=0,
        )
    argv = [
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--ignore-submodules=all",
        f"--unified={context_lines}",
    ]
    if staged:
        argv.append("--cached")
    if normalized_path is not None:
        argv.extend(["--", normalized_path])
    result = run_hardened_git(
        root,
        argv,
        read_only=True,
        timeout_seconds=GIT_READ_TIMEOUT_SECONDS,
        max_stdout_bytes=MAX_DIFF_BYTES,
        max_stderr_bytes=MAX_GIT_STDERR_BYTES,
    )
    if result.stderr_truncated or (result.exit_code != 0 and not result.stdout_truncated):
        raise _git_failure(result, root)
    return WorkspaceGitDiffView(
        workspace_id=workspace_id,
        workspace_state=workspace_state,
        repository=True,
        diff=result.stdout,
        staged=staged,
        path=normalized_path,
        context_lines=context_lines,
        truncated=result.stdout_truncated,
        output_bytes=result.stdout_bytes,
    )


__all__ = [
    "GIT_READ_TIMEOUT_SECONDS",
    "MAX_DIFF_BYTES",
    "MAX_STATUS_BYTES",
    "GitBranchView",
    "GitReadError",
    "GitReadTimeout",
    "GitReadUnavailable",
    "GitRepositoryLayout",
    "GitStatusEntryView",
    "HardenedGitResult",
    "WorkspaceGitDiffView",
    "WorkspaceGitStatusView",
    "discover_git_repository",
    "hardened_git_argv",
    "hardened_git_environment",
    "initialize_hardened_git",
    "inspect_git_repository",
    "read_diff",
    "read_status",
    "require_git_repository",
    "run_hardened_git",
]
