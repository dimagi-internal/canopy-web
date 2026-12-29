"""scripts/pre_push.py: the quick rules run before a push, in a clone that was never set up."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from scripts import pre_push


@pytest.fixture
def clone(tmp_path, monkeypatch):
    """A clone of a repository, a remote to push to, and no `uv` but a stand-in that ends as told."""
    monkeypatch.delenv("CI", raising=False)
    who = {f"GIT_{role}_{what}": "t@example.com" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
    env = {**os.environ, **who, "GIT_CONFIG_GLOBAL": "/dev/null", "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"}
    work = tmp_path / "work"

    def git(*args):
        return subprocess.run(["git", *args], cwd=work, env=env, capture_output=True, text=True)

    subprocess.run(["git", "init", "-q", "--bare", str(tmp_path / "remote")], check=True)
    (work / "scripts").mkdir(parents=True)
    (work / "scripts/pre_push.py").write_text("")
    git("init", "-q")
    git("remote", "add", "origin", str(tmp_path / "remote"))
    git("add", "-A")
    git("commit", "-qm", "x")
    (tmp_path / "bin").mkdir()

    def ends(code):
        (tmp_path / "bin/uv").write_text(f"#!/bin/sh\nexit {code}\n")
        (tmp_path / "bin/uv").chmod(0o755)

    return work, git, ends


def test_a_broken_rule_stops_the_push_and_anything_else_lets_it_go(clone):
    work, git, ends = clone
    assert pre_push.install(work) and not pre_push.install(work)
    ends(pre_push.REFUSED)
    assert git("push", "origin", "HEAD:refs/heads/a").returncode != 0
    assert git("push", "--no-verify", "origin", "HEAD:refs/heads/a").returncode == 0
    ends(2)  # uv could not start: no network, no Python
    assert git("push", "origin", "HEAD:refs/heads/b").returncode == 0
    ends(pre_push.REFUSED)
    git("rm", "-q", "scripts/pre_push.py")
    git("commit", "-qm", "an older branch")
    assert git("push", "origin", "HEAD:refs/heads/c").returncode == 0


def test_a_hook_or_a_hooks_folder_somebody_chose_is_left_alone(clone):
    work, git, _ = clone
    git("config", "core.hooksPath", "elsewhere")
    assert not pre_push.install(work)
    git("config", "--unset", "core.hooksPath")
    hook = work / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n# mine\n")
    assert not pre_push.install(work) and "mine" in hook.read_text()


def test_ci_gets_no_hook(clone, monkeypatch):
    monkeypatch.setenv("CI", "true")
    assert not pre_push.install(clone[0])


def test_what_fails_is_named_and_what_is_slow_is_cut_short(clone, capfd):
    say = "print('[gw0] FAILED tests/test_a.py::test_b', flush=True); import time; time.sleep(60)"
    failed, unfinished = pre_push.run({
        "good": [sys.executable, "-c", ""],
        "bad": [sys.executable, "-c", "print('why'); raise SystemExit(1)"],
        "slow": [sys.executable, "-c", "import time; time.sleep(60)"],
        "slow and bad": [sys.executable, "-c", say],
    }, limit=3, root=clone[0])
    assert (failed, unfinished) == (["bad", "slow and bad"], ["slow", "slow and bad"])
    said = capfd.readouterr().err
    assert "why" in said and "tests/test_a.py::test_b" in said


def test_the_quick_guards_leave_out_only_the_long_sweeps():
    quick = pre_push.quick_guards()
    assert "tests/test_every_route_declares_its_gate.py" in quick
    assert "tests/test_two_tenant_isolation.py" not in quick


def test_the_runner_files_size_is_checked_before_a_push_of_the_runner_alone():
    """Only the merge queue said a change was over the limit, after its own checks had passed."""
    command = pre_push.checks("main", ["runner/ec2/cloud_runner.py"], 4)["The quick guards"]
    assert "tests/test_runner_size.py" in command


def test_the_longest_quick_guards_start_first():
    """Started last, they ran on alone when everything else was done, and the check was cut off at 97 percent."""
    weights = json.loads((pre_push.ROOT / "tests/fixtures/shard_weights.json").read_text())
    known = [weights[f] for f in pre_push.quick_guards() if f in weights]
    assert known == sorted(known, reverse=True)
    command = pre_push.checks("main", ["apps/agents/api.py"], 4)["The quick guards"]
    assert "--no-loadscope-reorder" in command          # or pytest-xdist puts them in its own order
