"""Which suites a merge-queue run needs: those the changes not yet on main could break.

    python3 scripts/ci_scope.py          # in Actions: writes the answers to $GITHUB_OUTPUT
    git diff --name-only --no-renames <base>...HEAD | python3 scripts/ci_scope.py --pr
                                         # a PR's: which tests read the docs it changed (`doc_readers`),
                                         # and which tests on a real machine it waits for (`REAL_MACHINES`)
    python3 scripts/ci_scope.py --doc-checks    # the docs' own checks, as arguments for pytest
    python3 scripts/ci_scope.py --frontend-reads    # what the frontend's code reads outside frontend/

Every suite runs unless EVERY changed file is somewhere listed below as unable to affect it, so a
new directory, a dependency or a workflow change runs everything. So does any doubt: GitHub not
answering, too many files to list, a branch that is not simply ahead of main.

The comparison is with main as it is now, never with the queue entry in front. The queue merges
a whole stack on its last entry's green, so that entry must run what every unmerged change in the
stack needs. Main itself only moves on a green run, so what is already there is proved.

ci.yml runs everything on main each night, which is what catches a wrong line here.
"""
from __future__ import annotations

import ast
import functools
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: What the frontend's code reads outside frontend/ (tests/test_ci_scope.py): a change to one runs its tests, on
#: the PR and in the queue.
FRONTEND_READS = ("apps/workspace_apps/bundled/", "apps/workspace_apps/bundle_client.js",
                  "apps/workspaces/permissions.py", "docs/vault/")
#: suite -> (where a change cannot affect it, the exceptions inside those places). A path ending
#: in "/" is a directory, any other a file.
CANNOT_AFFECT: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # Then only the backend tests that read or import something out there run (tests/_outside.py).
    "backend": (("frontend/", "runner/", "docs/", "site/"), ()),
    "packages": (
        ("apps/", "config/", "templates/", "tests/", "frontend/", "site/", "docs/"),
        ("docs/vault/", "docs/architecture/deploy.md", "docs/architecture/runner-jobs.md"),
    ),
    "frontend": (
        ("apps/", "config/", "templates/", "tests/", "runner/", "docs/"),
        FRONTEND_READS,
    ),
    # Its fake runner is built on the real runner's client, and its seed on the test fixtures.
    "browser": (("tests/", "runner/", "docs/"), ("tests/fixtures/", "runner/canopy_runner/canopy_runner/")),
}
#: The advisory checks that every PR and queue run makes, failing only what the change broke or made worse
#: (scripts/ci_new_failures.py): each reads only the files of the checkout.
DOC_CHECKS = ("tests/test_docs_evidence.py", "tests/test_docs_current_state.py",
              "tests/test_docs_links_resolve.py", "tests/test_claude_md_budget.py")
#: The root brokers of a runner box, and what each runs on a real systemd: a PR that changes one of these files
#: waits for that run. tests/test_broker_workflow_paths.py reads off the code whether a list is whole.
_EVERY_BROKER = ("runner/ec2/broker_base.py", "runner/ec2/cloud_runner.py")
BROKERS = {
    "turn_broker": (*_EVERY_BROKER, ".github/workflows/turn-broker-systemd.yml", "runner/ec2/turn_*.py",
                    "runner/ec2/agent_git.py", "runner/ec2/shared_env.py", "runner/ec2/prune_caches.py",
                    "runner/ec2/tests/turn_broker_on_systemd.py"),
    "job_broker": (*_EVERY_BROKER, ".github/workflows/job-broker-systemd.yml", "runner/ec2/job_broker.py",
                   "runner/ec2/tests/job_broker_on_systemd.py"),
}
#: What the Windows installer's test runs: the installer, and the runner's own code that sets it up and updates it.
_WINDOWS_INSTALLER = (
    ".github/workflows/runner-windows.yml", "runner/packaging/windows/*", "runner/packaging/smoke/*windows*",
    "runner/packaging/build_payload.py", "runner/packaging/manifest.py", "runner/packaging/versions.json",
    "runner/canopy_runner/scripts/*.ps1",
    *(f"runner/canopy_runner/canopy_runner/{name}.py"
      for name in ("bundle", "platform_jobs", "self_update", "setup_cmd", "update")),
)
#: Every run on a real machine a PR waits for when it changes one of these files, its docs aside. `windows` runs all of
#: the runner's own suites, so it has all of their code: a file left out could break it for the next PR.
#: `windows_installer` adds the slow test of the installer to that run.
REAL_MACHINES = {
    **BROKERS,
    "windows": (*_WINDOWS_INSTALLER, "runner/canopy_runner/*", "runner/canopy_acp/*"),
    "windows_installer": _WINDOWS_INSTALLER,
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


def is_doc(path: str) -> bool:
    return path.endswith(".md") or path.startswith("docs/")


@functools.cache
def _tracked() -> tuple[str, ...]:
    return tuple(subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
                 .stdout.splitlines())


@functools.cache
def _text(test: str) -> str:
    return (ROOT / test).read_text(encoding="utf-8")


@functools.cache
def _strings(test: str) -> frozenset[str]:
    """Every string in a test file's code: no comment or docstring."""
    nodes = list(ast.walk(ast.parse(_text(test))))
    docstrings = {id(n.value) for n in nodes if isinstance(n, ast.Expr)}
    return frozenset(n.value for n in nodes if isinstance(n, ast.Constant) and isinstance(n.value, str)
                     and id(n) not in docstrings)


def _reads(test: str, doc: str) -> bool:
    """Whether the code of `test` names `doc`: by its path, by a pattern it matches, or by its file name."""
    text = _text(test)
    folder, _, name = doc.rpartition("/")
    if name not in text and not re.search(r"\*\S*\.md", text):
        return False  # before parsing it, which is what takes time
    strings = _strings(test)
    if any((folder and doc in s) or ("*" in s and ".md" in s and (fnmatch(doc, s) or fnmatch(doc, f"*/{s}")))
           for s in strings):
        return True
    if not any(s == name or s.endswith(f"/{name}") for s in strings):
        return False
    if not folder:
        return bool(re.search(r"\b\w*(?:ROOT|REPO)\b", text))
    if sum(path.endswith(f"/{name}") or path == name for path in _tracked()) <= 1:
        return True
    # A name many folders have (README.md): joined to a constant folder, in a test that lives beside it.
    joined = rf"(?:[A-Z0-9_]{{2,}}|parent|\]) / [\"']{re.escape(name)}"
    return test.startswith(f"{folder}/") and bool(re.search(joined, text))


def doc_readers(files: Iterable[str]) -> dict[str, list[str]]:
    """The tests whose code names a changed doc, by the folder their suite runs from ("." is the
    backend's). A file that is all guards runs on every PR already, and one that is all advisory
    blocks nothing, so neither is listed."""
    docs = [f for f in files if is_doc(f)]
    found: dict[str, list[str]] = {}
    for test in _tracked() if docs else ():
        if not re.search(r"(^|/)tests/(.*/)?test_[^/]*\.py$", test) or not (ROOT / test).is_file():
            continue
        if (any(_reads(test, doc) for doc in docs)
                and not re.search(r"^pytestmark = pytest\.mark\.(guard|advisory)$", _text(test), re.M)):
            separate = test.split("/")[0] in ("runner", "packages", "sdk")
            suite = test[:test.index("/tests/")] if separate else "."
            found.setdefault(suite, []).append(test.removeprefix(f"{suite}/"))
    return found


def pr_main(files: list[str]) -> int:
    readers = doc_readers(files)
    _answer([
        *(f"{name}={str(any(fnmatch(f, p) for f in files if not is_doc(f) for p in paths)).lower()}"
          for name, paths in REAL_MACHINES.items()),
        f"backend={' '.join(readers.pop('.', []))}",
        # One "<folder> <file> <file>…" per suite, for a shell loop.
        f"others={';'.join(' '.join([suite, *tests]) for suite, tests in sorted(readers.items()))}",
    ])
    return 0


def _answer(lines: list[str]) -> None:
    print(*lines, sep="\n")
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a") as f:
            f.write("\n".join(lines) + "\n")


def not_on_main() -> list[str]:
    if base := os.environ.get("CI_SCOPE_BASE"):  # scripts/ci_local.py, on a branch: no GitHub to ask
        return subprocess.run(["git", "diff", "--name-only", "--no-renames", f"{base}...HEAD"],
                              capture_output=True, text=True, check=True).stdout.splitlines()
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
    _answer(lines)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--doc-checks"]:
        print(*DOC_CHECKS)
        sys.exit()
    if sys.argv[1:] == ["--frontend-reads"]:
        print(*FRONTEND_READS)
        sys.exit()
    sys.exit(pr_main(sys.stdin.read().split()) if sys.argv[1:] == ["--pr"] else main())
