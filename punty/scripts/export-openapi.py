#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs" / "implementation" / "openapi.json"


def rendered_spec() -> str:
    # Schema generation must not seed operator data or require live services.
    os.environ.setdefault("PUNTY_DEMO_SEED", "false")
    from punty.api.app import create_app

    return json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Export the deterministic FastAPI OpenAPI spec")
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail when the checked-in OpenAPI snapshot differs from the current application",
    )
    args = parser.parse_args()
    expected = rendered_spec()
    if args.check:
        if not OUTPUT.is_file() or OUTPUT.read_text(encoding="utf-8") != expected:
            print(f"stale OpenAPI snapshot: run {Path(__file__).name}")
            return 1
        print(f"OpenAPI snapshot is current: {OUTPUT}")
        return 0
    OUTPUT.write_text(expected, encoding="utf-8")
    print(OUTPUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
