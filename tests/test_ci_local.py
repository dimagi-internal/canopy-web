"""scripts/ci_local.py runs what CI will run: a step it left out unsaid would pass here by not running."""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess

import pytest

from scripts import ci_local
from tests._source import ROOT

pytestmark = pytest.mark.guard


@pytest.fixture
def branch(tmp_path):
    """A repository with this one's ci.yml and scripts, and a branch that changes the files it is given."""
    def git(*args):
        who = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=tmp_path, check=True,
                              capture_output=True, text=True, env={**os.environ, **who}).stdout.strip()

    (tmp_path / ".github/workflows").mkdir(parents=True)
    shutil.copy(ROOT / ".github/workflows/ci.yml", tmp_path / ".github/workflows/ci.yml")
    (tmp_path / "tests/fixtures").mkdir(parents=True)
    shutil.copy(ROOT / "tests/fixtures/shard_weights.json", tmp_path / "tests/fixtures/shard_weights.json")
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts/ci_scope.py", tmp_path / "scripts/ci_scope.py")
    for reader in ("tests/test_reads_the_guide.py", "runner/ec2/tests/test_reads_the_guide.py"):
        (tmp_path / reader).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / reader).write_text('GUIDE = "docs/guide.md"\n')
    (tmp_path / "tests/test_boards.py").write_text("from apps.boards import services\n")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "main")
    base = git("rev-parse", "HEAD")

    def changing(*files):
        for f in files:
            (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / f).write_text("x")
        git("add", "-A")
        git("commit", "-qm", "change")
        parts, only_ci = ci_local.plan(base, tmp_path)
        return parts, set(only_ci)

    return changing


def _titles(parts):
    return [title for title, _ in parts]


def _step(parts, name):
    return next(s for _, steps in parts for s in steps if s.name == name)


BACKEND = [f"Backend suite, {i} of 8" for i in range(1, 9)]
GUARDS = ["Guard tests, 1 of 2", "Guard tests, 2 of 2"]


def test_a_backend_change_runs_its_test_files_and_the_whole_backend_suite(branch):
    parts, only_ci = branch("apps/agents/models.py", "tests/test_agents.py")
    assert _titles(parts) == ["PR fast checks", *GUARDS, "The test files this PR changed, or that read a doc it changed", *BACKEND]
    assert _step(parts, "The test files this PR changed, or that read a doc it changed").env["CHANGED"] == "tests/test_agents.py"
    assert "PR frontend checks" not in _titles(parts) and "Frontend tests" not in _titles(parts)
    assert only_ci == {"Browser specs", *ci_local.ONLY_ON_POSTGRES}


def test_a_change_to_a_runners_root_broker_names_the_run_only_ci_can_do(branch):
    assert branch("runner/ec2/job_broker.py")[1] == {"Job broker", "Run the migration tests"}
    assert "Runner on Windows" in branch("runner/canopy_runner/canopy_runner/main.py")[1]


def test_a_change_to_a_module_runs_the_tests_that_name_it(branch):
    parts, _ = branch("apps/boards/services.py")
    title = "The tests about the code this PR changed"
    assert _titles(parts) == ["PR fast checks", *GUARDS, title, *BACKEND]
    assert _step(parts, title).env["ABOUT"] == "tests/test_boards.py"


def test_a_runner_change_runs_the_runner_suites(branch):
    parts, only_ci = branch("runner/ec2/cloud_runner.py")
    assert _step(parts, "The runner and package suites this PR changed").env["SUITES"] == "runner/ec2"
    assert _step(parts, "Run cloud_runner tests").cwd == "runner/ec2"
    # Only the backend tests that read out there, so half the parts.
    assert "Backend suite, 4 of 4" in _titles(parts)
    assert _step(parts, "Run pytest").env["PYTEST_ONLY_OUTSIDE_READERS"] == "1"
    assert "Browser specs" not in only_ci


def test_a_frontend_change_runs_the_related_tests_the_source_walks_and_the_whole_suite(branch):
    parts, _ = branch("frontend/src/App.tsx")
    names = [s.name for _, steps in parts for s in steps]
    assert "src/App.tsx" in _step(parts, "Vitest (files related to this PR's changes)").env["FILES"]
    assert {"Type check", "Vitest (every test that walks the source, or reads what changed outside it)", "Build"} <= set(names)
    assert [s.run for _, steps in parts for s in steps if s.name == "Run vitest"] == [
        f"npm run test -- --shard={i}/3" for i in (1, 2, 3)]
    assert "Run cloud_runner tests" not in names


def test_a_doc_change_runs_the_docs_checks_and_the_tests_that_read_it(branch):
    parts, _ = branch("docs/guide.md")
    checks = ci_local.here(_step(parts, "The docs' own checks"), "abc123").run
    assert checks.startswith("uv run python scripts/ci_new_failures.py abc123 ")
    changed = _step(parts, "The test files this PR changed, or that read a doc it changed")
    assert changed.env["CHANGED"] == "tests/test_reads_the_guide.py"
    others = _step(parts, "The runner and package tests that read those docs")
    assert others.env["OTHERS"] == "runner/ec2 tests/test_reads_the_guide.py"


def test_every_step_a_merge_waits_for_runs_here_or_is_named_with_its_reason(branch):
    """With everything changed, each shell step of the jobs behind the required check is in a part, chose
    the parts, prepares the machine, or is one only CI can run."""
    parts, only_ci = branch("a_new_directory/x.py", "frontend/src/App.test.tsx", "tests/test_agents.py",
                            "docs/guide.md", "apps/boards/services.py", "runner/canopy_acp/tests/test_acp.py")
    placed = {s.name for _, steps in parts for s in steps} | ci_local.SETUP | only_ci
    left_out = set()
    for event in (ci_local.PR, ci_local.QUEUE):
        for job in ci_local.jobs_of(event, ci_local.workflow()).values():
            if job["name"] not in ci_local.ONLY_IN_CI and "uses" not in job:
                chose = ci_local.decided_by(job)
                left_out |= {s["name"] for s in job["steps"] if "run" in s and s.get("id") not in chose} - placed
    assert left_out == {"Vitest (whole suite — the toolchain changed)"}  # instead of the related files
    parts, _ = branch("frontend/package.json")
    whole = [s.name for _, steps in parts for s in steps if s.run.startswith("npm run test")]
    assert whole == ["Vitest (whole suite — the toolchain changed)"] * 3  # and not again for the queue


def test_every_name_it_treats_apart_is_in_the_workflow():
    jobs = ci_local.workflow().values()
    names = {j.get("name") for j in jobs} | {s.get("name") for j in jobs for s in j.get("steps", [])}
    assert {*ci_local.SETUP, *ci_local.ONLY_IN_CI, *ci_local.PARTS, ci_local.BACKEND, *ci_local.ONLY_ON_POSTGRES,
            *ci_local.AT_ONCE} <= names


def test_no_step_reaches_for_cis_database(branch):
    parts, _ = branch("apps/agents/models.py", "tests/test_agents.py")
    for _, steps in parts:
        for step in steps:
            run = ci_local.here(step, "abc123", workers=2).run
            assert "pgtest" not in run and "--migrations" not in run and "HEAD^1" not in run, step.name
    suite = ci_local.here(_step(parts, "Run pytest"), "abc123", workers=2).run
    assert "-n 2 " in suite and 'not needs_migrations and not nightly' in suite


def test_with_postgresql_here_the_steps_that_need_it_run_as_ci_runs_them(branch, tmp_path):
    branch("apps/agents/models.py", "tests/test_agents.py")
    base = subprocess.run(["git", "rev-parse", "HEAD~1"], cwd=tmp_path, capture_output=True, text=True).stdout.strip()
    parts, only_ci = ci_local.plan(base, tmp_path, postgres=True)
    assert set(only_ci) == {"Browser specs"}
    suite = ci_local.here(_step(parts, "Run pytest"), base, workers=2, postgres=True)
    assert "--ds=config.settings.pgtest --reuse-db --migrations -n 2 " in suite.run and suite.databases == 2
    walks = ci_local.here(_step(parts, "Run the migration tests"), base, workers=2, postgres=True)
    assert "pgtest" in walks.run and walks.databases == 0
    assert ci_local.here(_step(parts, "Guard tests"), base, postgres=True).databases is None
    contract = ci_local.here(_step(parts, ci_local.CONTRACT), base, postgres=True)
    assert contract.run.endswith(f"contract_check.py {base}") and contract.databases == 0

    script = tmp_path / ci_local.POSTGRES
    script.write_text('#!/bin/sh\necho "$@" > ran\n')
    script.chmod(0o755)
    ci_local._shell(suite, base, tmp_path)
    assert (tmp_path / "ran").read_text().startswith("--run 2 bash -e -c uv run pytest")


def test_a_step_does_not_see_the_logins_of_the_agent_that_runs_it(tmp_path, monkeypatch):
    monkeypatch.setenv("CANOPY_WEB_PAT", "secret")
    monkeypatch.setenv("GH_TOKEN", "secret")
    step = ci_local.Step("j", "s", 'env > seen; echo "home=$HOME" >> "$GITHUB_OUTPUT"', ".",
                         {"CHANGED": "a.py", "DATABASE_URL": "postgres://localhost"})
    code, answers = ci_local._shell(step, "abc123", tmp_path)
    seen = (tmp_path / "seen").read_text()
    assert code == 0 and answers == {"home": os.environ["HOME"]}
    assert "CHANGED=a.py" in seen and "secret" not in seen and "DATABASE_URL" not in seen


def test_a_packages_lock_file_is_left_as_it_was(tmp_path):
    lock = tmp_path / "runner/x/uv.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("committed")
    with ci_local._locks_kept(tmp_path):
        lock.write_text("rewritten")
    assert lock.read_text() == "committed"


@pytest.mark.parametrize("expression, value", [
    ("github.event_name != 'pull_request' && github.event_name != 'push'", True),
    ("steps.scope.outputs.backend == 'false' && '1' || ''", "1"),
    ("steps.scope.outputs.never != 'false'", True),
    ("matrix.shard <= fromJSON(steps.scope.outputs.shards)", False),
    ("always() && !(github.event_name == 'merge_group')", False),
])
def test_an_expression_reads_as_github_reads_it(expression, value):
    context = {"github.event_name": "merge_group", "steps.scope.outputs.backend": "false",
               "steps.scope.outputs.shards": "2", "matrix.shard": 3}
    assert ci_local.evaluate(expression, context) == value


def test_a_parts_lint_runs_before_its_wait_and_an_error_ends_it_there(tmp_path, monkeypatch, capfd):
    """The lint takes a second, and stood four minutes behind another part of the same checkout."""
    waited = []

    @contextlib.contextmanager
    def turn(*args):
        waited.append((tmp_path / "log").read_text().split())
        yield

    def steps(lint):
        return [ci_local.Step("j", "Slow", "echo slow >> log", ".", {}),
                ci_local.Step("j", "Lint (ruff — pyflakes)", f"echo lint >> log; {lint}", ".", {})]

    monkeypatch.setattr(ci_local, "ROOT", tmp_path)
    monkeypatch.setattr(ci_local, "_git", lambda *args: args[0])
    monkeypatch.setattr(ci_local.pre_push, "install", lambda: False)
    monkeypatch.setattr(ci_local, "postgres_here", lambda: False)
    monkeypatch.setattr(ci_local, "one_at_a_time", turn)
    monkeypatch.setattr(ci_local, "machine_turn", turn)
    shell = ci_local._shell
    monkeypatch.setattr(ci_local, "_shell", lambda step, base, root: shell(step, base, tmp_path))
    monkeypatch.setattr(ci_local, "plan", lambda base, postgres: ([("Checks", steps("false"))], {}))
    assert ci_local.main(["1"]) == 1 and not waited
    said = capfd.readouterr().out
    assert "FAILED: Lint" in said and "has not run" in said
    (tmp_path / "log").unlink()
    monkeypatch.setattr(ci_local, "plan", lambda base, postgres: ([("Checks", steps("true"))], {}))
    assert ci_local.main(["1"]) == 0 and waited == [["lint"], ["lint"]]
    assert (tmp_path / "log").read_text().split() == ["lint", "slow"]
