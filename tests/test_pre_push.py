"""scripts/pre_push.py: the quick rules run before a push, in a clone that was never set up."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from scripts import guards, pre_push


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


RULES = ("test_time_limits.py", "test_claude_md_budget.py", "test_runner_size.py")


def _with_the_rules(work):
    (work / "tests").mkdir(exist_ok=True)
    for name in RULES:
        (work / "tests" / name).write_bytes((pre_push.ROOT / "tests" / name).read_bytes())


def test_a_file_over_its_size_limit_is_told_with_how_much_has_to_go(clone):
    """One push was refused three times for it, after more than a minute each."""
    work, git, _ = clone
    _with_the_rules(work)
    doc, runner = "docs/architecture/runners.md", "runner/ec2/cloud_runner.py"

    def commit(**files):
        for path, text in ((doc, files["doc"]), (runner, files["runner"])):
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            (work / path).write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", "x")
        return git("rev-parse", "HEAD").stdout.strip()

    base = commit(doc="é" * 50_000, runner="x\n" * 22_000)
    assert not pre_push.oversized(base, [doc, runner], work)
    over = commit(doc="é" * 50_005, runner="x\n" * 22_006)
    said = pre_push.oversized(base, [doc, runner, "apps/a.py"], work)
    assert "5 over its limit of 50,000" in said[0] and "6 over its limit of 22,000" in said[1] and len(said) == 2
    # Already over on main, and this push makes it shorter: not its doing.
    commit(doc="é" * 50_001, runner="x\n" * 22_001)
    assert not pre_push.oversized(over, [doc, runner], work)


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


def test_a_bare_time_limit_in_a_changed_test_is_told_with_its_line(clone):
    """A busy machine cut the guards off before this one, and the pull request failed in CI on it alone."""
    work, git, _ = clone
    _with_the_rules(work)
    bare = "import time\n\n\ndef test_a():\n    start = time.monotonic()\n    assert time.monotonic() - start < 1\n"
    texts = {"tests/test_pre_push.py": bare, "runner/ec2/tests/test_turn_adoption.py": bare.replace("< 1", "< 20"),
             "tests/test_guards_command.py": bare.replace("< 1", "< limit(1)"), "tests/test_ci_local.py": "def (", "scripts/guards.py": bare}
    for path, text in texts.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text, encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "x")
    changed = [*texts, "tests/test_deleted.py"]
    said = pre_push.tight_limits(changed, work)
    assert len(said) == 1 and said[0].startswith("tests/test_pre_push.py:6") and "limit(3)" in said[0]
    (work / "tests/test_pre_push.py").write_text("")  # what is pushed counts, not the file as it is now
    assert pre_push.tight_limits(changed, work) == said


BARE = "import time\n\n\ndef test_a():\n    start = time.monotonic()\n    assert time.monotonic() - start < 1\n"


@pytest.fixture
def real(clone, tmp_path, monkeypatch):
    """The clone with its hook, and a `uv` that runs the real script on it: branches `bare` and `good`, and `main`.

    The lint and the guards, which read the folder, only leave their names."""
    work, git, _ = clone
    (tmp_path / "main.py").write_text(
        f"import sys; sys.path.insert(0, {str(pre_push.ROOT)!r})\n"
        "from contextlib import nullcontext; from pathlib import Path; from scripts import pre_push as p\n"
        "git = p._git; p._git = lambda *a, cwd=None, **kw: git(*a, cwd=Path('.'), **kw)\n"
        "p.run = lambda commands, limit=None: print('RAN', *commands, file=sys.stderr) or ([], [])\n"
        "p.checks = lambda *a: {'guards': []}; p.access_review.compare = lambda base, head: {}\n"
        "p.guards.machine_turn = lambda *a, **kw: nullcontext()\n"
        "sys.exit(p.main())\n")
    (tmp_path / "bin/uv").write_text(
        f'#!/bin/sh\nwhile [ "$1" != scripts/pre_push.py ]; do shift; done; shift\nexec "{sys.executable}" "{tmp_path}/main.py" "$@"\n')
    (tmp_path / "bin/uv").chmod(0o755)
    _with_the_rules(work)
    git("add", "-A")
    git("commit", "-qm", "the rules")
    git("branch", "-M", "main")
    git("push", "-q", "origin", "main")
    git("fetch", "-q", "origin")
    for name, path, text in (("good", "a.py", ""), ("bare", "tests/test_\u00e9 quick.py", BARE)):
        git("checkout", "-qb", name, "main")
        (work / path).write_text(text, encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", name)
    assert pre_push.install(work)
    return work, git


def test_the_commits_pushed_are_checked_not_the_branch_checked_out(real):
    work, git = real
    said = git("push", "origin", "bare")
    assert said.returncode and "quick.py:6" in said.stderr and "RAN Lint" in said.stderr
    git("checkout", "-q", "good")
    for refs in (["bare"], ["bare:other"], ["good", "bare"], ["bare", "good"]):
        said = git("push", "origin", *refs)
        assert said.returncode and "quick.py:6" in said.stderr, refs
    said = git("push", "origin", "good")
    assert said.returncode == 0 and "RAN guards" in said.stderr


def test_a_branch_with_a_bare_limit_checked_out_stops_no_other_push(real):
    _, git = real
    said = git("push", "origin", "good")
    assert said.returncode == 0 and "RAN" not in said.stderr, "the lint and the guards read this folder, which is not pushed"
    assert "Not checked out here, so the lint and the guards are left to CI: good." in said.stderr
    git("tag", "released", "main")
    git("tag", "kept")
    for args in (["--delete", "good"], ["released"], ["kept"], ["main:refs/heads/again"], ["main"]):
        said = git("push", "origin", *args)
        assert said.returncode == 0 and "canopy-web" not in said.stderr, args


@pytest.mark.parametrize("rule, old, new, path, text", [
    ("test_claude_md_budget.py", "\nCEILING = 60_000", "\nCEILING = 70_000", "CLAUDE.md", "x" * 60_005),
    ("test_time_limits.py", "\nLOOSE = 15", "\nLOOSE = 0", "tests/test_quick.py", BARE),
])
def test_a_branch_that_changes_a_rule_with_its_file_is_not_held_to_the_folders_rule(real, rule, old, new, path, text):
    """CI takes the limit from the commit too. The commit's own rule is code, which is not run here."""
    work, git = real
    git("checkout", "-qb", "raised", "main")
    guard = work / "tests" / rule
    assert old in guard.read_text()
    guard.write_text(guard.read_text().replace(old, new))
    (work / path).write_text(text)
    git("add", "-A")
    git("commit", "-qm", "raised")
    for folder in ("good", "raised"):  # the rule is the one of the script that runs, whatever is checked out
        git("checkout", "-q", folder)
        said = git("push", "origin", f"raised:from-{folder}")
        assert said.returncode == 0 and path in said.stderr and f"tests/{rule}" in said.stderr and "left to CI" in said.stderr


def test_the_branches_that_got_no_lint_and_no_guards_are_named(real):
    _, git = real
    git("checkout", "-q", "good")
    git("branch", "second", "main")
    git("checkout", "-q", "second")
    git("commit", "-q", "--allow-empty", "-m", "nothing changed")
    git("checkout", "-qb", "third")
    (real[0] / "b.py").write_text("")
    git("add", "-A")
    git("commit", "-qm", "third")
    said = git("push", "origin", "good", "second", "third", "good:copy")
    assert said.returncode == 0 and "RAN guards" in said.stderr
    assert "Not checked out here, so the lint and the guards are left to CI: good, copy." in said.stderr


def test_by_hand_the_branch_checked_out_is_checked_and_nothing_is_waited_for(real, tmp_path):
    work, git = real
    # A pipe nobody writes to or closes, as an agent's shell may have.
    by_hand = subprocess.Popen([sys.executable, str(tmp_path / "main.py")], cwd=work, stdin=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        assert by_hand.wait(60) == pre_push.REFUSED and "quick.py:6" in by_hand.stderr.read()
    finally:
        by_hand.kill()


def test_an_older_checkout_does_not_put_its_own_hook_back(clone):
    """All worktrees share one hook, and an older install writes over any that has its line."""
    work, _, _ = clone
    hook = work / ".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\n# {pre_push.MARKER}\n")
    assert pre_push.install(work) and pre_push.MARKER not in hook.read_text()
    assert not pre_push.install(work)


def test_a_push_that_changes_an_access_rule_says_its_text_needs_a_review(monkeypatch, capfd):
    """The pull request's own check was the first to say so, after the push and everything else had passed."""
    monkeypatch.setattr(pre_push, "_git", lambda *args, **kw: "apps/agents/access.py")
    monkeypatch.setattr(pre_push, "checks", lambda *args: {})
    monkeypatch.setattr(pre_push, "run", lambda *args: ([], []))
    monkeypatch.setattr(pre_push, "unbumped", lambda *args: [])
    monkeypatch.setattr(pre_push, "oversized", lambda *args: [])
    monkeypatch.setattr(pre_push.access_review, "compare", lambda base, head: {"apps/agents/access.py may_read": "x"})
    assert pre_push.main() == 0  # the text is not written yet: said, never refused
    said = capfd.readouterr().err
    assert "apps/agents/access.py may_read" in said and "scripts/access_review.py" in said
    assert "don't queue it" in said  # a version queued before its review had a gap the review then found
    monkeypatch.setattr(pre_push.access_review, "compare", lambda base, head: {})
    assert pre_push.main() == 0 and "access_review" not in capfd.readouterr().err

    def cannot(base, head):
        raise SystemExit("git merge-base: no such commit")
    monkeypatch.setattr(pre_push.access_review, "compare", cannot)
    assert pre_push.main() == 0


CLEAN, WRONG, HANGS = "", "print('F401 unused'); raise SystemExit(1)", "import time; time.sleep(60)"


@pytest.fixture
def push(tmp_path, monkeypatch, capfd):
    """`main` for a branch with one changed file and stand-ins for the lint and the guards.

    push(lint) gives (what it ended with, what it said, whether the guards ran); push.calls has what it ran, when and for
    how long at most."""
    lock, ran, calls = tmp_path / "lock", tmp_path / "ran", []
    git = {"merge-base": "base", "diff": "apps/agents/access.py", "rev-parse": str(tmp_path)}
    guard = [sys.executable, "-c", f"open({str(ran)!r}, 'w')"]
    monkeypatch.setattr(pre_push, "_git", lambda *args, **kw: git[args[0]])
    monkeypatch.setattr(pre_push, "checks", lambda *args: {"The quick guards": guard})
    monkeypatch.setattr(pre_push, "unbumped", lambda *args: [])
    monkeypatch.setattr(pre_push, "oversized", lambda *args: [])
    monkeypatch.setattr(pre_push.access_review, "compare", lambda base, head: {})
    monkeypatch.setattr(pre_push, "allowed", lambda: 20)
    monkeypatch.setattr(pre_push.signal, "signal", lambda *args: None)
    monkeypatch.setattr(guards, "machine_lock", lambda: lock)
    real = pre_push.run

    def run(commands, limit=None):
        calls.append((list(commands), time.monotonic(), limit))
        return real(commands, limit)

    def go(lint):
        monkeypatch.setattr(pre_push, "LINT", {"Lint": [sys.executable, "-c", lint]}, raising=False)
        code = pre_push.main()
        return code, capfd.readouterr().err, ran.exists()

    monkeypatch.setattr(pre_push, "run", run)
    go.calls, go.lock, go.git = calls, lock, git
    return go


@pytest.fixture
def held(push):
    """Another run has the machine for as long as the test lasts."""
    fcntl = pytest.importorskip("fcntl")
    with open(push.lock, "a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        yield


def test_a_lint_error_stops_the_push_without_waiting_for_another_run(push, held):
    """It was said only after the wait for another session's tests, and the push stopped only after the guards."""
    code, said, guards_ran = push(WRONG)
    assert code == pre_push.REFUSED and "F401 unused" in said and "Not pushed" in said
    assert "WAITING" not in said and not guards_ran


def test_a_lint_error_on_a_free_machine_stops_the_push_before_the_guards(push):
    code, said, guards_ran = push(WRONG)
    assert code == pre_push.REFUSED and "F401 unused" in said and not guards_ran


def test_a_file_over_its_limit_stops_the_push_without_waiting_or_running_the_guards(push, held, monkeypatch):
    monkeypatch.setattr(pre_push, "oversized", lambda *args: ["runners.md: 5 over"])
    code, said, guards_ran = push(CLEAN)
    assert code == pre_push.REFUSED and "runners.md: 5 over" in said and "WAITING" not in said and not guards_ran


def test_a_bare_time_limit_stops_the_push_without_waiting_or_running_the_guards(push, held, monkeypatch):
    monkeypatch.setattr(pre_push, "tight_limits", lambda *args: ["tests/test_a.py:6"])
    code, said, guards_ran = push(CLEAN)
    assert code == pre_push.REFUSED and "tests/test_a.py:6" in said and "WAITING" not in said and not guards_ran


def test_with_the_lint_clean_the_guards_still_wait_their_turn(push, held, monkeypatch):
    monkeypatch.setattr(pre_push, "TURN", 3)
    code, said, guards_ran = push(CLEAN)
    assert code == 0 and guards_ran and "WAITING" in said and "starts beside it" in said
    (lint, began, _), (long, then, _) = push.calls
    assert lint == ["Lint"] and long == ["The quick guards"] and then - began >= 2.9


def test_a_lint_that_hangs_uses_up_the_wait_and_no_more(push, held, monkeypatch):
    """Cut off, it gets the guards' time too, as on a machine too busy for it; the push takes no longer than before."""
    monkeypatch.setattr(pre_push, "TURN", 2)
    monkeypatch.setattr(pre_push, "allowed", lambda: 3)
    code, said, guards_ran = push(HANGS)
    assert code == 0 and guards_ran and "Not finished" in said and "Lint" in said
    (_, began, first), (long, then, rest) = push.calls
    assert first == 2 and set(long) == {"Lint", "The quick guards"}
    assert rest <= 3 and then - began + rest <= 2 + 3 + 0.1


def test_a_push_with_no_changed_file_runs_nothing_and_waits_for_nobody(push, held):
    push.git["diff"] = ""
    assert push(WRONG) == (0, "", False) and not push.calls


def test_without_file_locks_the_quick_part_and_the_guards_run_all_the_same(push, monkeypatch):
    monkeypatch.setitem(sys.modules, "fcntl", None)  # as on Windows
    code, said, guards_ran = push(CLEAN)
    assert code == 0 and guards_ran and "WAITING" not in said
    assert push(WRONG)[0] == pre_push.REFUSED


def test_a_changed_access_rule_is_named_before_the_wait_and_a_missing_version_stops_the_push_there(push, held, monkeypatch):
    monkeypatch.setattr(pre_push, "TURN", 1)
    monkeypatch.setattr(pre_push.access_review, "compare", lambda base, head: {"apps/agents/access.py may_read": "x"})
    code, said, guards_ran = push(CLEAN)
    assert code == 0 and guards_ran and 0 < said.index("may_read") < said.index("WAITING")
    monkeypatch.setattr(pre_push, "unbumped", lambda *args: ["still 0.1.0"])
    code, said, _ = push(WRONG)  # both are said at once
    assert code == pre_push.REFUSED and "still 0.1.0" in said and "F401" in said and "WAITING" not in said


def test_a_push_stopped_during_the_quick_part_leaves_no_lint_running(clone):
    work, git, _ = clone
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (work / "a.py").write_text("")
    git("add", "-A")
    git("commit", "-qm", "a change")
    code = ("import sys; sys.path.insert(0, %r); from pathlib import Path; from scripts import pre_push as p; "
            "git, run = p._git, p.run; p._git = lambda *a, cwd=None: git(*a, cwd=Path('.')); "
            "p.run = lambda commands, limit=None: run(commands, limit, Path('.')); "
            "p.LINT = {'Lint': ['sh', '-c', 'echo $$ > pid; exec sleep 60']}; p.main()")
    stopped = subprocess.Popen([sys.executable, "-c", code % str(pre_push.ROOT)], cwd=work)
    pid = work / "pid"
    for _ in range(300):
        if pid.exists() and pid.read_text().strip():
            break
        time.sleep(0.1)
    stopped.terminate()
    stopped.wait(20)
    with pytest.raises(ProcessLookupError):
        for _ in range(50):   # its new parent may take a moment to clear it
            os.kill(int(pid.read_text()), 0)
            time.sleep(0.1)


def test_the_lint_finds_what_ci_would_refuse(clone):
    (clone[0] / "a.py").write_text("import json\n")
    assert pre_push.run(pre_push.LINT, 30, clone[0]) == (["Lint"], [])
    (clone[0] / "a.py").write_text("")
    assert pre_push.run(pre_push.LINT, 30, clone[0]) == ([], [])
