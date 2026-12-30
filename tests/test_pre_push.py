"""scripts/pre_push.py: the quick rules run before a push, in a clone that was never set up."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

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


def test_the_guards_about_a_changed_file_go_before_all_others():
    """Cut short on a busy machine, the check had not reached the runner file's size, and CI failed on it."""
    first = pre_push.quick_guards(changed=["runner/ec2/cloud_runner.py"])
    about = [f for f in first if "cloud_runner.py" in (pre_push.ROOT / f).read_text()]
    assert about and set(first[:len(about)]) == set(about)
    assert sorted(first) == sorted(pre_push.quick_guards())
    command = pre_push.checks("main", ["runner/ec2/cloud_runner.py"], 4)["The quick guards"]
    assert next(a for a in command if a.startswith(("tests/test_", "apps/"))) in about


def test_a_busy_machine_gets_one_process_that_starts_with_the_guards_about_the_change(monkeypatch):
    """Seen with eight sessions on four cores: 150 s went by and no worker had run a test."""
    for load, count in ((0.5, "3"), (20.0, "0")):
        monkeypatch.setattr(pre_push.os, "getloadavg", lambda load=load: (load, load, load))
        command = pre_push.checks("main", ["runner/ec2/cloud_runner.py"], 4)["The quick guards"]
        assert command[command.index("-n") + 1] == count


@pytest.mark.parametrize("line", ["tests/test_a.py::test_x FAILED  [ 5%]", "[gw0] [ 5%] FAILED tests/test_a.py::test_x"])
def test_a_rule_that_broke_before_the_cut_stops_the_push_with_workers_or_without(clone, capfd, line):
    code = f"import time; print({line!r}, flush=True); time.sleep(30)"
    failed, unfinished = pre_push.run({"Guards": [sys.executable, "-c", code]}, limit=3, root=clone[0])
    assert failed == ["Guards"] and unfinished == ["Guards"]
    assert "tests/test_a.py::test_x" in capfd.readouterr().err


def test_a_push_that_is_stopped_leaves_no_check_running(clone):
    code = ("import signal, sys; sys.path.insert(0, %r); from scripts import pre_push; "
            "signal.signal(signal.SIGTERM, lambda *_: sys.exit(1)); "
            "pre_push.run({'Guards': ['sh', '-c', 'echo $$ > pid; exec sleep 60']}, 50, root=pre_push.Path('.'))")
    push = subprocess.Popen([sys.executable, "-c", code % str(pre_push.ROOT)], cwd=clone[0])
    pid = clone[0] / "pid"
    for _ in range(300):
        if pid.exists() and pid.read_text().strip():
            break
        time.sleep(0.1)
    push.terminate()
    push.wait(20)
    with pytest.raises(ProcessLookupError):
        for _ in range(50):   # its new parent may take a moment to clear it
            os.kill(int(pid.read_text()), 0)
            time.sleep(0.1)


def test_a_check_cut_short_says_how_far_it_got(clone, capfd):
    line = "import time; print('tests/test_a.py::test_x PASSED', flush=True); time.sleep(30)"
    failed, unfinished = pre_push.run({"Guards": [sys.executable, "-c", line]}, limit=3, root=clone[0])
    assert not failed and unfinished == ["Guards (1 test file(s) done)"]


@pytest.mark.parametrize("given,seconds", [("", 80), ("120000", 80), ("270000", 150), ("600000", 150), ("soon", 80)])
def test_the_check_takes_the_time_the_machine_gives_a_command(monkeypatch, given, seconds):
    monkeypatch.setenv("BASH_DEFAULT_TIMEOUT_MS", given)
    assert pre_push.allowed() == seconds
    assert not given.isdecimal() or pre_push.TURN + seconds < int(given) / 1000


def test_a_published_package_changed_without_a_new_version_is_told_before_the_push(clone):
    """Only CI said so, after the pull request had been handed over as finished."""
    work, git, _ = clone
    package = work / "frontend/packages/canopy-ui"
    (package / "src").mkdir(parents=True)
    (package / "package.json").write_text('{"version": "0.1.0"}')
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").stdout.strip()
    (package / "src/a.ts").write_text("export {}")
    git("add", "-A")
    git("commit", "-qm", "source")
    changed = ["frontend/packages/canopy-ui/src/a.ts"]
    assert "still 0.1.0" in pre_push.unbumped(base, changed, work)[0]
    assert not pre_push.unbumped(base, ["frontend/src/a.ts"], work)
    (package / "package.json").write_text('{"version": "0.2.0"}')
    git("commit", "-qam", "version")
    assert not pre_push.unbumped(base, changed, work)


def test_changed_frontend_tests_run_with_late_answers_where_the_frontend_is_installed(tmp_path):
    test = tmp_path / "frontend/src/A.test.tsx"
    test.parent.mkdir(parents=True)
    test.write_text("")
    changed = ["frontend/src/A.test.tsx", "frontend/src/A.tsx", "frontend/src/Deleted.test.tsx"]
    assert not pre_push.late_answers(changed, tmp_path)         # not installed: CI has the word
    vitest = tmp_path / "frontend/node_modules/.bin/vitest"
    vitest.parent.mkdir(parents=True)
    vitest.write_text('#!/bin/sh\necho "$VITEST_SLOW_MOCKS_MS $@" > ran\n')
    vitest.chmod(0o755)
    (command,) = pre_push.late_answers(changed, tmp_path).values()
    subprocess.run(command, cwd=tmp_path, check=True)
    assert (tmp_path / "frontend/ran").read_text() == "300 run --passWithNoTests src/A.test.tsx\n"
    assert not pre_push.late_answers(["frontend/src/A.tsx"], tmp_path)


def test_stale_api_types_stop_a_push_and_a_machine_that_cannot_tell_does_not(clone, monkeypatch):
    """A reworded route docstring passed here and failed on the pull request."""
    monkeypatch.setattr(pre_push.shutil, "which", lambda name: "/bin/npx")
    name = "The frontend's API types"
    for changed in (["apps/agents/api.py"], ["config/urls.py"], [pre_push.gen_api_types.TYPES]):
        assert name in pre_push.checks("main", changed, 4), changed
    for changed in (["apps/agents/tests/test_a.py"], ["tests/test_a.py"], ["docs/a.md"], ["frontend/src/A.tsx"]):
        assert not pre_push.api_types(changed), changed
    command = pre_push.api_types(["apps/agents/api.py"])[name]
    script = clone[0] / "scripts/gen_api_types.py"
    for code, refused in ((pre_push.gen_api_types.STALE, [name]), (1, []), (0, [])):
        script.write_text(f"raise SystemExit({code})")
        assert pre_push.run({name: command}, root=clone[0]) == (refused, [])
    monkeypatch.setattr(pre_push.shutil, "which", lambda name: None)
    assert not pre_push.api_types(["apps/agents/api.py"])


def test_a_push_that_changes_an_access_rule_says_its_text_needs_a_review(monkeypatch, capfd):
    """The pull request's own check was the first to say so, after the push and everything else had passed."""
    monkeypatch.setattr(pre_push, "_git", lambda *args, **kw: "apps/agents/access.py")
    monkeypatch.setattr(pre_push, "checks", lambda *args: {})
    monkeypatch.setattr(pre_push, "run", lambda commands: ([], []))
    monkeypatch.setattr(pre_push, "unbumped", lambda *args: [])
    monkeypatch.setattr(pre_push.access_review, "compare", lambda base, head: {"apps/agents/access.py may_read": "x"})
    assert pre_push.main() == 0  # the text is not written yet: said, never refused
    said = capfd.readouterr().err
    assert "apps/agents/access.py may_read" in said and "scripts/access_review.py" in said
    monkeypatch.setattr(pre_push.access_review, "compare", lambda base, head: {})
    assert pre_push.main() == 0 and "access_review" not in capfd.readouterr().err

    def cannot(base, head):
        raise SystemExit("git merge-base: no such commit")
    monkeypatch.setattr(pre_push.access_review, "compare", cannot)
    assert pre_push.main() == 0
