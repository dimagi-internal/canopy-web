"""scripts/api_types.py regenerates `generated.ts` in one command, and CI checks it with the same one."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import api_types

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def generator(monkeypatch, tmp_path):
    """The code generator stood in for: it writes the schema's title, so no npm package is fetched."""
    def run(schema: Path, out: Path) -> None:
        out.write_text(json.loads(schema.read_text())["info"]["title"])

    monkeypatch.setattr(api_types, "run_generator", run)
    monkeypatch.setattr(api_types, "schema", lambda: {"info": {"title": "now"}})
    monkeypatch.setattr(api_types, "GENERATED", tmp_path / "generated.ts")
    return tmp_path / "generated.ts"


def test_it_writes_the_types_with_no_server_running(generator):
    generator.write_text("before")
    assert api_types.main([]) == 0
    assert generator.read_text() == "now"


def test_check_fails_on_stale_types_says_the_fix_and_changes_nothing(generator, capsys):
    generator.write_text("before")
    assert api_types.main(["--check"]) == 1
    assert generator.read_text() == "before"
    out = capsys.readouterr().out
    assert "uv run --extra dev python scripts/api_types.py" in out and "+now" in out


def test_check_passes_on_current_types(generator):
    generator.write_text("now")
    assert api_types.main(["--check"]) == 0


def test_the_generator_version_is_the_one_the_frontend_declares():
    declared = json.loads((ROOT / "frontend/package.json").read_text())["devDependencies"]["openapi-typescript"]
    assert f"openapi-typescript@{declared}" in api_types.generator_command(Path("a.json"), Path("b.ts"))


def test_ci_checks_the_types_with_this_command_and_no_recipe_of_its_own():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert "scripts/api_types.py --check" in ci
    assert "get_openapi_schema" not in ci
