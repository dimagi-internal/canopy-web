"""The first test command in a fresh clone runs the tests, or says which one does."""
from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from tests._packages import NEEDED, missing

ROOT = Path(__file__).resolve().parents[1]
#: The folders with a test suite and a project file of their own.
PARTS = sorted(p.parent for folder in ("packages", "runner", "sdk") for p in (ROOT / folder).glob("*/pyproject.toml")
               if "pytest" in tomllib.loads(p.read_text(encoding="utf-8")).get("tool", {}))


@pytest.mark.guard
@pytest.mark.parametrize("part", PARTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_part_takes_the_same_command(part):
    extras = tomllib.loads((part / "pyproject.toml").read_text(encoding="utf-8"))["project"].get("optional-dependencies", {})
    assert any("pytest" in need for need in extras.get("dev", [])), (
        "`uv run --extra dev pytest` must work here too: give it a `dev` extra with pytest and what its tests import")


def test_a_python_without_the_packages_is_told_the_command():
    assert missing(lambda name: object()) == ""
    said = missing(lambda name: None if name == "canopy_sdk" else object())
    assert "no canopy_sdk." in said and "uv run --extra dev pytest" in said
    assert all(name in missing(lambda name: None) for name in NEEDED)
