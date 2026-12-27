"""One command regenerates the frontend's API types, and CI checks them with that same command."""
import json

import yaml

from tests._source import ROOT

COMMAND = "scripts/gen_api_types.py"


def test_ci_checks_the_types_with_the_command_people_run():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    checks = [s["run"] for j in jobs.values() for s in j.get("steps", []) if "frontend types" in str(s.get("name"))]
    assert checks and all(run.strip() == f"uv run python {COMMAND} --check" for run in checks)


def test_the_npm_script_without_a_server_is_the_same_command():
    package = json.loads((ROOT / "frontend/package.json").read_text())
    assert COMMAND in package["scripts"]["gen:api:local"]
