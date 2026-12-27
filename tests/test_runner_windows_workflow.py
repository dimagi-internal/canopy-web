"""A pull request that changes the runner waits for its tests on a real Windows machine, once."""
from __future__ import annotations

import subprocess
from fnmatch import fnmatch

import pytest
import yaml

from scripts import ci_scope
from tests._source import ROOT

pytestmark = pytest.mark.guard

WORKFLOW = ".github/workflows/runner-windows.yml"


def test_only_the_required_check_runs_it_on_a_change():
    # YAML 1.1 reads the key `on` as true. Its own `pull_request` or `push` would be a second run nobody waits for.
    assert set(yaml.safe_load((ROOT / WORKFLOW).read_text())[True]) == {"schedule", "workflow_dispatch", "workflow_call"}
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    assert [key for key, job in ci.items() if job.get("uses") == f"./{WORKFLOW}"] == ["pr-windows"]


def test_every_file_its_suites_can_fail_on_makes_a_pr_wait():
    """Its suites are all of the runner's, so what any file of theirs breaks would otherwise hold up the next PR."""
    paths = ci_scope.REAL_MACHINES["windows"]
    tracked = subprocess.run(["git", "ls-files", "runner/canopy_runner", "runner/canopy_acp", "runner/packaging/windows"],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    assert len(tracked) > 100
    assert [f for f in (WORKFLOW, *tracked) if not any(fnmatch(f, p) for p in paths)] == []
    assert [p for p in paths if not any(fnmatch(f, p) for f in ci_scope._tracked())] == []


@pytest.mark.parametrize(("path", "waits"), [
    ("runner/canopy_runner/canopy_runner/main.py", "true"), ("runner/canopy_acp/tests/test_client.py", "true"),
    ("runner/canopy_runner/README.md", "false"), ("runner/ec2/cloud_runner.py", "false"), ("apps/agents/models.py", "false"),
])
def test_only_the_runners_code_makes_a_pr_wait(path, waits, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    ci_scope.pr_main([path])
    assert f"windows={waits}" in capsys.readouterr().out.splitlines()
