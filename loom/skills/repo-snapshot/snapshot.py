"""L3 resource for the repo-snapshot skill: emit a JSON snapshot of a git repo.

Its *output* is what enters the agent's context (context-package §7) — the model
never reads this source. Usage: ``python snapshot.py [repo-path]``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout.strip()


def main() -> int:
    repo = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    status = _git(repo, "status", "--porcelain")
    recent = _git(repo, "log", "-3", "--pretty=%h %s").splitlines()
    print(
        json.dumps(
            {
                "repo": str(repo),
                "branch": branch,
                "dirty": bool(status),
                "changed_files": len(status.splitlines()) if status else 0,
                "recent": recent,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
