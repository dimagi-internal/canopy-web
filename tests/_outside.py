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

import pytest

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
        self.opened: str | None = None
        self.imports: dict[str | None, str] = {}
        self.places = tuple(f"{ROOT / d}{os.sep}" for d in OUTSIDE)
        sys.addaudithook(self._saw)

    def _saw(self, event: str, args: tuple) -> None:
        # Only noted: raised from here, it would reach whoever opened the file, often a thread
        # whose death leaves the test waiting for ever.
        if self.file is None or self.opened or event not in ("open", "os.listdir", "os.scandir"):
            return
        path = args[0]
        if not isinstance(path, (str, os.PathLike)) or not os.path.abspath(path).startswith(self.places):
            return
        if event == "open" or os.fspath(path) not in sys.path:  # else Python looking for a module
            self.opened = os.fspath(path)

    def _begin(self, nodeid: str) -> None:
        rel = nodeid.split("::")[0]
        self.opened = None
        self.file = rel if rel.endswith(".py") and not reads_outside(rel) else None

    def _end(self) -> None:
        reader, opened = self.file, self.opened or self.imports.get(self.file)
        self.file = None
        assert not opened, (
            f"{reader} opened {opened}, and tests/_outside.py does not know it reads anything outside the "
            "backend, so a merge that changes only that file would skip it. Name the path in the test, "
            "or widen `_NAMES_IT`.")

    @pytest.hookimpl(wrapper=True)
    def pytest_make_collect_report(self, collector):
        self._begin(collector.nodeid)
        report = yield
        if self.opened:  # by importing the file: each of its tests says so
            self.imports[self.file] = self.opened
        self.file = None
        return report

    def pytest_runtest_logstart(self, nodeid) -> None:
        self._begin(nodeid)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self):
        result = yield
        self._end()
        return result
