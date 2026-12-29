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
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "frontend/openapi.json"  # gitignored
TYPES = "frontend/src/api/generated.ts"
#: How --check ends on stale types. Any other failure is node, the network or the schema itself.
STALE = 9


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
    parser.add_argument("--check", action="store_true", help=f"exit {STALE} when the committed types are out of date")
    args = parser.parse_args(argv)
    write_schema()
    # Beside the committed file, never over it: a check cut short must not leave its result in somebody's tree.
    with tempfile.TemporaryDirectory(dir=ROOT / "frontend") as folder:
        out = f"{Path(folder).relative_to(ROOT).as_posix()}/generated.ts" if args.check else TYPES
        subprocess.run(["npx", "--yes", generator(), SCHEMA, "--output", out, "--immutable"], cwd=ROOT, check=True)
        if not args.check or (ROOT / out).read_bytes() == (ROOT / TYPES).read_bytes():
            return 0
        subprocess.run(["git", "--no-pager", "diff", "--no-index", "--", TYPES, out], cwd=ROOT, check=False)
    print(f"::error file={TYPES}::{TYPES} is out of date with the OpenAPI schema.\n"
          "A route, a schema or a route's docstring changed. Write it, and commit the result:\n"
          "    uv run --extra dev python scripts/gen_api_types.py")
    return STALE


if __name__ == "__main__":
    raise SystemExit(main())
