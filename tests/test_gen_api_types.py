"""One command regenerates the frontend's API types, and CI checks them with that same command."""
import json
import re

import yaml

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
