"""One command regenerates the frontend's API types, and CI checks them with that same command."""
import json
import re
import subprocess

import yaml

from scripts import gen_api_types
from tests._source import ROOT

COMMAND = "scripts/gen_api_types.py"
#: The test settings install dev packages, which `uv run` alone leaves out of a new checkout's environment.
RUN = f"uv run --extra dev python {COMMAND}"


def test_ci_checks_the_types_with_the_command_people_run():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    checks = [s["run"] for j in jobs.values() for s in j.get("steps", []) if "frontend types" in str(s.get("name"))]
    assert checks and all(run.strip() == f"{RUN} --check" for run in checks)


def test_the_npm_script_without_a_server_is_the_same_command():
    package = json.loads((ROOT / "frontend/package.json").read_text())
    assert package["scripts"]["gen:api:local"] == f"cd .. && {RUN}"


def test_every_place_that_names_the_command_works_in_a_new_checkout():
    for path in ("CLAUDE.md", COMMAND):
        named = re.findall(rf"uv run .*?{re.escape(COMMAND)}", (ROOT / path).read_text(encoding="utf-8"))
        assert named and set(named) == {RUN}, path


def test_the_check_says_the_types_are_stale_and_leaves_the_file_alone(tmp_path, monkeypatch):
    types = tmp_path / gen_api_types.TYPES
    types.parent.mkdir(parents=True)
    monkeypatch.setattr(gen_api_types, "ROOT", tmp_path)
    monkeypatch.setattr(gen_api_types, "write_schema", lambda: None)
    monkeypatch.setattr(gen_api_types, "generator", lambda: "openapi-typescript@0")

    def run(cmd, **kwargs):
        if cmd[0] == "npx":
            (tmp_path / cmd[cmd.index("--output") + 1]).write_text("new")
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(gen_api_types.subprocess, "run", run)

    types.write_text("old")
    assert gen_api_types.main(["--check"]) == gen_api_types.STALE and types.read_text() == "old"
    assert gen_api_types.main([]) == 0 and types.read_text() == "new"
    assert gen_api_types.main(["--check"]) == 0
