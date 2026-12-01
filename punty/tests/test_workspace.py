import contextlib
import os
from pathlib import Path

import pytest

from punty.errors import PolicyDenied
from punty.workspace.manager import WorkspaceFileTooLarge, WorkspaceManager


def test_workspace_path_safety(state, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    result = state.workspace.write_text(root, "nested/example.txt", "hello")
    assert result["sha256"]
    assert state.workspace.read_text(root, "nested/example.txt") == "hello"
    with pytest.raises(PolicyDenied):
        state.workspace.read_text(root, "../../etc/passwd")


def test_workspace_text_writes_have_a_hard_byte_ceiling(state, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()

    with pytest.raises(WorkspaceFileTooLarge, match="streamed upload"):
        state.workspace.write_text(
            root,
            "too-large.txt",
            "x" * (WorkspaceManager.MAX_TEXT_WRITE_BYTES + 1),
        )

    assert not (root / "too-large.txt").exists()


def test_text_write_atomically_replaces_a_raced_final_symlink(
    state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    target = root / "target.txt"
    real_replace = os.replace

    def race_then_replace(source: str | Path, destination: str | Path) -> None:
        target.symlink_to(outside)
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", race_then_replace)

    state.workspace.write_text(root, "target.txt", "inside")

    assert target.read_text() == "inside"
    assert not target.is_symlink()
    assert outside.read_text() == "outside"


def test_text_read_refuses_a_raced_final_symlink(
    state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "target.txt"
    target.write_text("inside")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    real_check = state.workspace._regular_file_without_symlinks

    def race_after_check(checked_root: Path, relative: str | Path, *, label: str) -> Path:
        checked = real_check(checked_root, relative, label=label)
        checked.unlink()
        checked.symlink_to(outside)
        return checked

    monkeypatch.setattr(state.workspace, "_regular_file_without_symlinks", race_after_check)

    with pytest.raises(OSError):
        state.workspace.read_text(root, "target.txt")


def test_workspace_root_must_remain_inside_configured_allowlist(state, tmp_path: Path) -> None:
    with pytest.raises(PolicyDenied, match="PUNTY_WORKSPACE_ALLOWED_ROOTS"):
        state.workspace.authorize_workspace_root(Path("/etc"))

    escape = tmp_path / "workspace-link"
    escape.symlink_to("/etc", target_is_directory=True)
    with pytest.raises(PolicyDenied, match="PUNTY_WORKSPACE_ALLOWED_ROOTS"):
        state.workspace.list_files(escape)


def test_delete_file_refuses_a_symlinked_parent_component(state, tmp_path: Path) -> None:
    """A swapped parent component must never let a delete reach outside the root.

    Path-based containment alone is racy, so the delete path walks the directory chain
    with O_NOFOLLOW descriptors instead of re-resolving the string.
    """
    root = tmp_path / "workspace"
    (root / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("do not delete", encoding="utf-8")

    (root / "swapped").symlink_to(outside, target_is_directory=True)

    with pytest.raises(PolicyDenied):
        state.workspace.delete_file(root, "swapped/victim.txt")
    assert victim.exists()


def test_delete_file_refuses_a_symlink_and_preserves_its_target(state, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "target.txt"
    target.write_text("keep", encoding="utf-8")
    link = root / "link.txt"
    link.symlink_to(target)

    with pytest.raises(PolicyDenied):
        state.workspace.delete_file(root, "link.txt")
    assert target.exists()
    assert link.is_symlink()


def test_delete_file_removes_a_regular_file(state, tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    state.workspace.write_text(root, "nested/example.txt", "hello")
    result = state.workspace.delete_file(root, "nested/example.txt")
    assert result == {"path": "nested/example.txt", "deleted": True}
    assert not (root / "nested/example.txt").exists()


def test_delete_file_survives_a_concurrent_parent_symlink_swap(state, tmp_path: Path) -> None:
    """Race the exact TOCTOU a security audit exploited against the old implementation.

    A writer flips a parent directory to a symlink pointing outside the workspace while
    deletes run. No iteration may remove the file outside the root.
    """
    import threading

    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"

    racedir = root / "racedir"
    stop = threading.Event()

    def flip() -> None:
        while not stop.is_set():
            try:
                if racedir.is_symlink():
                    racedir.unlink()
                    racedir.mkdir()
                else:
                    if racedir.exists():
                        for child in racedir.iterdir():
                            child.unlink()
                        racedir.rmdir()
                    racedir.symlink_to(outside, target_is_directory=True)
            except OSError:
                pass

    flipper = threading.Thread(target=flip, daemon=True)
    flipper.start()
    try:
        for _ in range(2000):
            victim.write_text("do not delete", encoding="utf-8")
            with contextlib.suppress(
                PolicyDenied, FileNotFoundError, NotADirectoryError, ValueError
            ):
                state.workspace.delete_file(root, "racedir/victim.txt")
            assert victim.exists(), "delete escaped the workspace root through a symlinked parent"
    finally:
        stop.set()
        flipper.join(timeout=5)
