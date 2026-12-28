"""Regenerate the frontend's API types from the backend's OpenAPI schema, with no server running.

    uv run --extra dev python scripts/gen_api_types.py           # rewrite frontend/src/api/generated.ts
    uv run --extra dev python scripts/gen_api_types.py --check   # fail when that would change it, and change nothing (what CI runs)

Run it after changing a route, a schema or a route's docstring, and commit the result.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "frontend/openapi.json"  # gitignored
TYPES = "frontend/src/api/generated.ts"


def write_schema() -> None:
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings.test"
    sys.path.insert(0, str(ROOT))
    import django

    django.setup()
    from apps.api.api import api

    (ROOT / SCHEMA).write_text(json.dumps(api.get_openapi_schema(), indent=2), encoding="utf-8")


def generator() -> str:
    """The generator at the version the frontend declares, so every run formats alike."""
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    return "openapi-typescript@" + package["devDependencies"]["openapi-typescript"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="exit 1 when the committed types are out of date")
    args = parser.parse_args(argv)
    write_schema()
    before = (ROOT / TYPES).read_bytes() if args.check else b""
    try:
        subprocess.run(["npx", "--yes", generator(), SCHEMA, "--output", TYPES, "--immutable"], cwd=ROOT, check=True)
        stale = args.check and (ROOT / TYPES).read_bytes() != before
        if stale:
            subprocess.run(["git", "--no-pager", "diff", "--", TYPES], cwd=ROOT, check=False)
    finally:
        if args.check:
            (ROOT / TYPES).write_bytes(before)
    if stale:
        print(f"::error file={TYPES}::{TYPES} is out of date with the OpenAPI schema.\n"
              "A route, a schema or a route's docstring changed. Write it, and commit the result:\n"
              "    uv run --extra dev python scripts/gen_api_types.py")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
