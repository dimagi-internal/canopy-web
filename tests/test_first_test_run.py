"""The first test command in a fresh clone runs the tests, or says which one does."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from tests._packages import NEEDED, missing
from tests._uv import dev_tools, would_install

ROOT = Path(__file__).resolve().parents[1]
#: The folders with a test suite and a project file of their own.
PARTS = sorted(p.parent for folder in ("packages", "runner", "sdk") for p in (ROOT / folder).glob("*/pyproject.toml")
               if "pytest" in tomllib.loads(p.read_text(encoding="utf-8")).get("tool", {}))


#: Standard library only, and found by its own tests: runs from the top without being installed there.
FROM_THE_TOP_WITHOUT = {"canopy_acp"}


@pytest.mark.guard
@pytest.mark.parametrize("part", PARTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_part_takes_the_same_command(part):
    extras = tomllib.loads((part / "pyproject.toml").read_text(encoding="utf-8"))["project"].get("optional-dependencies", {})
    assert any("pytest" in need for need in extras.get("dev", [])), (
        "`uv run --extra dev pytest` must work here too: give it a `dev` extra with pytest and what its tests import")


@pytest.mark.guard
@pytest.mark.parametrize("part", PARTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_the_top_has_what_every_part_s_tests_import(part):
    """The same command runs them from the top of the repo, so its environment holds the part itself."""
    top = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    paths = {ROOT / source["path"] for source in top["tool"]["uv"]["sources"].values() if "path" in source}
    assert part in paths or part.name in FROM_THE_TOP_WITHOUT


@pytest.mark.guard
def test_the_plain_command_has_the_tests_tools_at_the_top(tmp_path):
    """`uv run pytest` as people and agents type it: the same environment as with `--extra dev`."""
    plain = would_install(tmp_path / "plain")
    assert dev_tools() <= plain
    assert plain == would_install(tmp_path / "extra", "--extra", "dev")


def test_a_python_without_the_packages_is_told_the_command():
    assert missing(lambda name: object()) == ""
    said = missing(lambda name: None if name == "canopy_sdk" else object())
    assert "no canopy_sdk." in said and "uv run --extra dev pytest" in said
    assert all(name in missing(lambda name: None) for name in NEEDED)
