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
    tracked = subprocess.run(["git", "ls-files", "runner/canopy_runner", "runner/canopy_acp", "runner/testing",
                              "runner/packaging/windows"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    assert len(tracked) > 100
    assert [f for f in (WORKFLOW, *tracked) if not any(fnmatch(f, p) for p in paths)] == []
    assert [p for p in paths if not any(fnmatch(f, p) for f in ci_scope._tracked())] == []


@pytest.mark.parametrize(("path", "suites", "installer"), [
    ("runner/canopy_runner/canopy_runner/main.py", "true", "false"),
    ("runner/canopy_acp/tests/test_client.py", "true", "false"),
    ("runner/canopy_runner/canopy_runner/self_update.py", "true", "true"),
    ("runner/packaging/windows/canopy-runner.iss", "true", "true"),
    ("runner/canopy_runner/README.md", "false", "false"), ("runner/ec2/cloud_runner.py", "false", "false"),
    ("apps/agents/models.py", "false", "false"),
])
def test_only_the_runners_code_makes_a_pr_wait_and_only_the_installers_for_long(path, suites, installer, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    ci_scope.pr_main([path])
    assert {f"windows={suites}", f"windows_installer={installer}"} <= set(capsys.readouterr().out.splitlines())


def test_the_slow_installer_test_runs_nightly_and_for_a_pr_that_changes_it():
    jobs = yaml.safe_load((ROOT / WORKFLOW).read_text())["jobs"]
    assert "if" not in jobs["unit"]
    assert jobs["lifecycle"]["if"] == "github.event_name != 'pull_request' || inputs.installer"
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    # Not "false" is yes: a list that could not be made runs everything.
    assert ci["pr-windows"]["with"] == {"installer": "${{ needs.pr-fast-checks.outputs.windows_installer != 'false' }}"}
