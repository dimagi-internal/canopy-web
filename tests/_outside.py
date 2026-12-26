"""The backend tests that read or import something outside the backend: the frontend's source, the
runner's code, the docs, the site.

A merge-queue run whose changes are all out there runs only these (`PYTEST_ONLY_OUTSIDE_READERS`,
set by ci.yml from scripts/ci_scope.py). They are found by what their code names, generously. The
nightly run of the whole suite sets `PYTEST_CHECK_OUTSIDE_READERS`, which fails any OTHER test that
opens a file out there, so a reader these patterns miss is found by the next morning.
"""
from __future__ import annotations

import ast
import functools
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTSIDE = ("frontend", "runner", "docs", "site")

#: As code, so a path in a comment or a docstring does not count: a path out there, joined or
#: whole; an import of the runner's code; or a walk that starts at the root of the repo.
_NAMES_IT = re.compile(
    r"/ [\"'](?:frontend|runner|docs|site)\b|[\"'/](?:frontend|runner|docs|site)/|\b(?:canopy_runner|cloud_runner|canopy_acp)\b"
    r"|\btests\._source\b|rglob|\bglob\(|os\.walk|ls-files|\b\w*(?:ROOT|REPO)\b|BASE_DIR|parents\[|\.parent\.parent")
_HELPER = re.compile(r"^\s*(?:from|import) (tests(?:\.\w+)*)(?: import (.+))?", re.M)


def _code(text: str) -> str:
    """The file without its comments and docstrings."""
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if (isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and ast.get_docstring(node, clean=False) is not None):
            node.body[0] = ast.Pass()
    return ast.unparse(tree)


@functools.cache
def reads_outside(rel: str) -> bool:
    """Whether the Python file at `rel` names anything out there, itself or through a test helper."""
    text = (ROOT / rel).read_text()
    if _NAMES_IT.search(text) and _NAMES_IT.search(_code(text)):
        return True
    for module, names in _HELPER.findall(text):
        base = module.replace(".", "/")
        for helper in (base, *(f"{base}/{name.strip(' ()').split(' as ')[0]}" for name in names.split(","))):
            path = f"{helper}.py"
            if path != rel and (ROOT / path).is_file() and reads_outside(path):
                return True
    return False


class Watch:
    """A pytest plugin: a test file `reads_outside` does not name fails when it opens a file out there."""

    def __init__(self) -> None:
        self.file: str | None = None
        self.places = tuple(f"{ROOT / d}{os.sep}" for d in OUTSIDE)
        sys.addaudithook(self._saw)

    def _saw(self, event: str, args: tuple) -> None:
        if self.file is None or event not in ("open", "os.listdir", "os.scandir"):
            return
        path = args[0]
        if not isinstance(path, (str, os.PathLike)) or not os.path.abspath(path).startswith(self.places):
            return
        if event != "open" and os.fspath(path) in sys.path:
            return  # Python looking for a module, not the test
        reader, self.file = self.file, None  # so reporting it does not come back here
        raise AssertionError(
            f"{reader} opened {path}, and tests/_outside.py does not know it reads anything outside the "
            "backend, so a merge that changes only that file would skip it. Name the path in the test, "
            "or widen `_NAMES_IT`.")

    def _during(self, nodeid: str) -> None:
        rel = nodeid.split("::")[0]
        self.file = rel if rel.endswith(".py") and not reads_outside(rel) else None

    def pytest_collectstart(self, collector) -> None:
        self._during(collector.nodeid)

    def pytest_collectreport(self) -> None:
        self.file = None

    def pytest_runtest_logstart(self, nodeid) -> None:
        self._during(nodeid)

    def pytest_runtest_logfinish(self) -> None:
        self.file = None
