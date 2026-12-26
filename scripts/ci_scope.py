"""Which suites a merge-queue run needs: those the changes not yet on main could break.

    python3 scripts/ci_scope.py          # in Actions: writes the answers to $GITHUB_OUTPUT

Every suite runs unless EVERY changed file is somewhere listed below as unable to affect it, so a
new directory, a dependency or a workflow change runs everything. So does any doubt: GitHub not
answering, too many files to list, a branch that is not simply ahead of main.

The comparison is with main as it is now, never with the queue entry in front. The queue merges
a whole stack on its last entry's green, so that entry must run what every unmerged change in the
stack needs. Main itself only moves on a green run, so what is already there is proved.

ci.yml runs everything on main each night, which is what catches a wrong line here.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterable

#: suite -> (where a change cannot affect it, the exceptions inside those places). A path ending
#: in "/" is a directory, any other a file.
CANNOT_AFFECT: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # Then only the backend tests that read or import something out there run (tests/_outside.py).
    "backend": (("frontend/", "runner/", "docs/", "site/"), ()),
    "packages": (
        ("apps/", "config/", "templates/", "tests/", "frontend/", "site/", "docs/"),
        ("docs/vault/", "docs/architecture/deploy.md"),
    ),
    # The exceptions are what its tests import from outside frontend/ (tests/test_ci_scope.py).
    "frontend": (
        ("apps/", "config/", "templates/", "tests/", "runner/", "docs/"),
        ("apps/workspace_apps/", "apps/workspaces/permissions.py", "docs/vault/"),
    ),
    # Its fake runner is built on the real runner's client, and its seed on the test fixtures.
    "browser": (("tests/", "runner/", "docs/"), ("tests/fixtures/", "runner/canopy_runner/canopy_runner/")),
}
#: GitHub lists at most this many files in a comparison.
MOST_FILES = 300


def _under(path: str, places: tuple[str, ...]) -> bool:
    return any(path.startswith(p) if p.endswith("/") else path == p for p in places)


def needed(files: Iterable[str]) -> dict[str, bool]:
    """Whether each suite is needed for these changed files. No files is doubt, so everything."""
    files = list(files)
    return {
        suite: not files or any(not _under(f, places) or _under(f, exceptions) for f in files)
        for suite, (places, exceptions) in CANNOT_AFFECT.items()
    }


def files_in(comparison: dict) -> list[str]:
    """The changed files of a GitHub comparison, a renamed one under both names; none when in doubt."""
    files = comparison.get("files") or []
    if comparison.get("status") != "ahead" or len(files) >= MOST_FILES:
        return []
    return [name for f in files for name in (f["filename"], f.get("previous_filename")) if name]


def not_on_main() -> list[str]:
    if os.environ.get("GITHUB_EVENT_NAME") != "merge_group":
        return []
    path = f"repos/{os.environ['GITHUB_REPOSITORY']}/compare/main...{os.environ['GITHUB_SHA']}"
    try:
        out = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=30, check=True).stdout
        return files_in(json.loads(out))
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        print(f"::notice::Could not compare with main, so every suite runs: {type(exc).__name__}")
        return []


def main() -> int:
    files = not_on_main()
    suites = needed(files)
    print(f"{len(files)} files not on main yet:" if files else "Everything runs.", *files[:50], sep="\n  ")
    lines = [f"{suite}={str(on).lower()}" for suite, on in suites.items()]
    lines.append(f"backend_shards={4 if suites['backend'] else 2}")
    print(*lines, sep="\n")
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a") as f:
            f.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
