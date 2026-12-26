"""Regenerate the frontend's API types from the routes, in one command and with no server running.

    uv run --extra dev python scripts/api_types.py           # write frontend/src/api/generated.ts
    uv run --extra dev python scripts/api_types.py --check   # fail if it is stale, changing nothing (CI)

It needs no `npm install`: the generator is fetched at the version `frontend/package.json` declares.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATED = ROOT / "frontend/src/api/generated.ts"
COMMAND = "uv run --extra dev python scripts/api_types.py"
#: Lines of the difference a failed check prints.
SHOWN = 200


def schema() -> dict:
    """The OpenAPI document this checkout's routes give."""
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.test")
    import django

    django.setup()
    from apps.api.api import api

    return api.get_openapi_schema()


def generator_command(source: Path, out: Path) -> list[str]:
    """The frontend's own generator version, so a local run and CI never differ in formatting."""
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    version = package["devDependencies"]["openapi-typescript"]
    return ["npx", "--yes", f"openapi-typescript@{version}", str(source), "--output", str(out), "--immutable"]


def run_generator(source: Path, out: Path) -> None:
    subprocess.run(generator_command(source, out), check=True, stdout=subprocess.DEVNULL)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if generated.ts is stale; change nothing")
    check = parser.parse_args(argv).check
    with tempfile.TemporaryDirectory() as folder:
        source, out = Path(folder) / "openapi.json", Path(folder) / "generated.ts"
        source.write_text(json.dumps(schema(), indent=2), encoding="utf-8")
        run_generator(source, out)
        new = out.read_text(encoding="utf-8")
    old = GENERATED.read_text(encoding="utf-8") if GENERATED.exists() else ""
    if new == old:
        print("generated.ts is up to date.")
        return 0
    if not check:
        GENERATED.write_text(new, encoding="utf-8")
        print("generated.ts is regenerated: commit it.")
        return 0
    print("::error file=frontend/src/api/generated.ts::generated.ts is out of date with the OpenAPI schema.")
    print("A route, a schema or a route docstring changed. Regenerate it and commit the result:")
    print(f"    {COMMAND}")
    diff = difflib.unified_diff(old.splitlines(), new.splitlines(), "committed", "regenerated", lineterm="", n=1)
    print("\n".join(line for line, _ in zip(diff, range(SHOWN))))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
