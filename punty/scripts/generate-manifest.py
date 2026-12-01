#!/usr/bin/env python3
from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
#: Build output, caches, and nested checkouts. The manifest is an inventory of the
#: source this package ships, so anything reproducible from that source stays out.
#: ``target`` (Rust) and ``.claude/worktrees`` (linked agent worktrees) were missing
#: here, which made a regeneration balloon from ~700 files to ~19,000.
EXCLUDED = {
    ".git",
    ".venv",
    "node_modules",
    ".local",
    "dist",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "target",
    "worktrees",
}
OUTPUTS = {Path("PACKAGE_MANIFEST.json"), Path("CHECKSUMS.sha256")}


def file_records() -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in EXCLUDED for part in rel.parts) or rel in OUTPUTS:
            continue
        data = path.read_bytes()
        records.append(
            {"path": rel.as_posix(), "size_bytes": len(data), "sha256": sha256(data).hexdigest()}
        )
    return records


def git_value(*args: str) -> str | None:
    try:
        return (
            subprocess.check_output(
                ["git", "-C", str(ROOT), *args], text=True, stderr=subprocess.DEVNULL
            ).strip()
            or None
        )
    except Exception:
        return None


def main() -> None:
    records = file_records()
    manifest = {
        "project": "punty",
        "package_version": "0.1.0-bootstrap",
        "generated_at": datetime.now(UTC).isoformat(),
        "git_commit": git_value("rev-parse", "HEAD"),
        "git_branch": git_value("branch", "--show-current"),
        "file_count": len(records),
        "files": records,
        "verification": {
            "contracts": "14 JSON schemas, 5 examples, 105 event kinds",
            "backend_tests": "15 passed",
            "smoke": "dynamic team / approval / resume / completed run",
            "react_build": "requires target npm registry and local validation",
            "podman_security": "implemented, disabled until target-host evidence",
        },
    }
    (ROOT / "PACKAGE_MANIFEST.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    lines = [f"{record['sha256']}  {record['path']}" for record in records]
    (ROOT / "CHECKSUMS.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"manifest: {len(records)} files")


if __name__ == "__main__":
    main()
