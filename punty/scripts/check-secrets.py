#!/usr/bin/env python3
"""Conservative source-tree secret scan for the bootstrap gate.

This is not a replacement for a dedicated scanner. It catches common accidental keys and
non-empty credential assignments while avoiding generated reference documents and Git data.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = {".git", ".venv", "node_modules", ".local", "dist", "__pycache__", ".pytest_cache"}
# docs/reference holds generated/approved binaries; .claude/worktrees holds transient specialist
# checkouts that are scanned on their own branches, not as part of this tree.
EXCLUDED_PREFIXES = {Path("docs/reference"), Path(".claude/worktrees")}
TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".css",
    ".html",
    ".sh",
    ".sql",
    ".env",
}
PATTERNS = [
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    (
        "non-empty credential assignment",
        re.compile(
            r"(?m)^\s*(?:OPENAI|ANTHROPIC|GOOGLE|GEMINI|AWS|NATS|POSTGRES|DATABASE|MCP|API|SECRET|TOKEN)[A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)\s*=\s*[^\s#][^\r\n]*$"
        ),
    ),
]


def included(path: Path) -> bool:
    rel = path.relative_to(ROOT)
    if any(part in EXCLUDED_DIRS for part in rel.parts):
        return False
    if any(rel == prefix or prefix in rel.parents for prefix in EXCLUDED_PREFIXES):
        return False
    if path.name == ".env.example":
        return True
    return path.suffix.lower() in TEXT_SUFFIXES or path.name in {
        "Makefile",
        "justfile",
        "CLAUDE.md",
        "START_HERE.md",
    }


def main() -> int:
    findings: list[str] = []
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file() or not included(path):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        # Empty placeholders in .env.example are intended.
        if path.name == ".env.example":
            text = "\n".join(
                line for line in text.splitlines() if not re.match(r"^[A-Z0-9_]+=$", line.strip())
            )
        for label, pattern in PATTERNS:
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                findings.append(f"{path.relative_to(ROOT)}:{line}: {label}")
    if findings:
        print("Potential secrets detected:", file=sys.stderr)
        print("\n".join(findings), file=sys.stderr)
        return 1
    print("secret scan: no common credential material detected")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
