"""What a merge-queue run may leave out (scripts/ci_scope.py): only what its changes cannot break."""
from __future__ import annotations

import json
import os
import re
import subprocess

import pytest
import yaml

from scripts import ci_scope
from tests import _outside
from tests._source import ROOT

pytestmark = pytest.mark.guard


def _runs(*files: str) -> set[str]:
    return {suite for suite, on in ci_scope.needed(files).items() if on}


EVERYTHING = set(ci_scope.CANNOT_AFFECT)


@pytest.mark.parametrize("files, runs", [
    (["frontend/src/App.tsx"], {"frontend", "browser"}),
    (["runner/ec2/cloud_runner.py", "docs/architecture/runners.md"], {"packages"}),
    (["runner/canopy_runner/canopy_runner/client.py"], {"packages", "browser"}),
    (["apps/agents/models.py"], {"backend", "browser"}),
    (["tests/test_agents.py"], {"backend"}),
    (["docs/architecture/testing.md"], set()),
    (["docs/vault/zk-v3/zk_v3_vectors.json"], {"packages", "frontend"}),
    (["apps/workspace_apps/bundled/hiring/pages/today.jsx"], {"backend", "frontend", "browser"}),
    (["apps/workspace_apps/services.py"], {"backend", "browser"}),
    # One file is enough to need a suite, whatever the others are.
    (["docs/a.md", "frontend/src/App.tsx", "apps/agents/models.py"], {"backend", "frontend", "browser"}),
])
def test_a_change_runs_what_it_can_break(files, runs):
    assert _runs(*files) == runs


@pytest.mark.parametrize("files", [
    [], ["uv.lock"], ["pyproject.toml"], ["conftest.py"], [".github/workflows/ci.yml"], ["scripts/ci_scope.py"],
    ["packages/canopy_transcript/x.py"], ["a_new_directory/x.py"], ["frontend/src/App.tsx", "Dockerfile"],
])
def test_anything_unknown_runs_everything(files):
    assert _runs(*files) == EVERYTHING


def test_a_comparison_it_cannot_trust_names_no_files():
    one = [{"filename": "docs/a.md"}]
    assert ci_scope.files_in({"status": "ahead", "files": one}) == ["docs/a.md"]
    assert ci_scope.files_in({"status": "diverged", "files": one}) == []
    assert ci_scope.files_in({"status": "ahead", "files": one * ci_scope.MOST_FILES}) == []


def test_a_file_moved_out_of_the_backend_counts_as_a_backend_change():
    moved = {"filename": "docs/a.py", "previous_filename": "apps/agents/a.py"}
    assert "backend" in _runs(*ci_scope.files_in({"status": "ahead", "files": [moved]}))


def test_what_the_frontend_reads_outside_itself_runs_the_frontend():
    """A path that climbs out of `frontend/` in its source names a file the frontend suite depends on."""
    frontend = ROOT / "frontend"
    read = set()
    for file in [*frontend.glob("src/**/*.ts*"), *frontend.glob("*.config.ts")]:
        for path in re.findall(r"""["'`](\.\.?/[^"'`?*]*)""", file.read_text()):
            target = (file.parent / path).resolve()
            if not target.is_relative_to(frontend) and target.is_relative_to(ROOT):
                read.add(target.relative_to(ROOT).as_posix() + ("/" if target.is_dir() else ""))
    assert "apps/workspaces/permissions.py" in read
    assert [path for path in sorted(read) if "frontend" not in _runs(path)] == []


def test_what_the_runner_and_package_tests_read_of_the_docs_runs_them():
    skipped = [f for f in ci_scope._tracked() if ci_scope.is_doc(f) and "packages" not in _runs(f)]
    assert "docs/architecture/testing.md" in skipped
    readers = ci_scope.doc_readers(skipped)
    readers.pop(".")
    assert readers == {}, "add the doc they read to the packages' exceptions in CANNOT_AFFECT"


@pytest.mark.parametrize("doc, suite, reader", [
    ("docs/architecture/runner-jobs.md", "runner/ec2", "tests/test_plain_jobs.py"),
    ("docs/vault/zk-v3/zk_v3_reference.py", "runner/ec2", "tests/test_aws_broker_sealed.py"),
    ("docs/vault/chat-v3/chat_v3_vectors.json", ".", "tests/test_crypto_agility.py"),
    ("CLAUDE.md", ".", "tests/test_embedding_doc_is_true.py"),
])
def test_a_changed_doc_names_the_tests_that_read_it(doc, suite, reader):
    assert reader in ci_scope.doc_readers([doc, "apps/agents/models.py"]).get(suite, [])


def test_only_the_tests_that_name_a_changed_doc_are_picked():
    assert ci_scope.doc_readers(["apps/agents/models.py", "runner/ec2/cloud_runner.py"]) == {}
    assert ci_scope.doc_readers(["docs/architecture/pulse.md"]) == {}
    # A bare README.md in a test's temporary folder is not this one.
    assert "runner/ec2" not in ci_scope.doc_readers(["runner/ec2/README.md"])


def _answers(monkeypatch, tmp_path, *files):
    out = tmp_path / "out"
    out.unlink(missing_ok=True)
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    ci_scope.pr_main(list(files))
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


def test_a_prs_changes_answer_with_their_readers_and_brokers(monkeypatch, tmp_path):
    said = _answers(monkeypatch, tmp_path, "docs/architecture/runner-jobs.md")
    assert said["others"] == "runner/ec2 tests/test_plain_jobs.py"
    assert _answers(monkeypatch, tmp_path, "apps/agents/models.py") == {
        "turn_broker": "false", "job_broker": "false", "windows": "false", "windows_installer": "false",
        "backend": "", "others": ""}
    said = _answers(monkeypatch, tmp_path, "docs/a.md", "runner/ec2/turn_self_check.py")
    assert (said["turn_broker"], said["job_broker"], said["windows"]) == ("true", "false", "false")


def _jobs() -> dict:
    return yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]


def test_a_pr_runs_what_was_picked_for_its_changes():
    job = _jobs()["pr-fast-checks"]
    assert any("ci_scope.py --pr" in step.get("run", "") for step in job["steps"])
    assert all(f"steps.changes.outputs.{name}" in str(job["steps"]) for name in ("backend", "others"))
    assert set(job["outputs"]) == set(ci_scope.REAL_MACHINES)


@pytest.mark.parametrize("job", ["pr-fast-checks", "test-migrations-and-packages"])
def test_the_docs_checks_run_on_every_pr_and_on_the_merged_result(job):
    """Run only on a PR that edits a doc, two changes that each fit put a guide over its limit on main."""
    (step,) = [s for s in _jobs()[job]["steps"] if s.get("name") == "The docs' own checks"] or [{}]
    assert "ci_new_failures.py" in step.get("run", "") and "--only-new-fail" in step["run"]
    assert "ci_scope.py --doc-checks" in step["run"]
    assert step.get("if") in (None, "github.event_name != 'push'")
    assert [f for f in ci_scope.DOC_CHECKS if not (ROOT / f).is_file()] == []


def _gate(event: str, needed: str = "false", **results: str) -> int:
    """The required check's own program, on these job results."""
    jobs = _jobs()
    on_pr = event == "pull_request"
    needs = {key: {"result": "success" if key.startswith("pr-") == on_pr else "skipped", "outputs": {}}
             for key in jobs["test-backend-gate"]["needs"]}
    needs["pr-fast-checks"]["outputs"] = {name: needed for name in ci_scope.REAL_MACHINES} if on_pr else {}
    for key, result in results.items():
        needs[key.replace("_", "-")]["result"] = result
    run = jobs["test-backend-gate"]["steps"][0]["run"]
    return subprocess.run(["bash", "-e", "-c", run], capture_output=True,
                          env={**os.environ, "RESULTS": json.dumps(needs), "EVENT": event}).returncode


@pytest.mark.parametrize("name", ["turn_broker", "job_broker", "windows"])
def test_the_required_check_waits_for_a_real_machine_only_when_the_pr_needs_it(name):
    job = f"pr_{name}"
    assert _gate("pull_request", **{job: "skipped"}) == 0
    assert _gate("pull_request", needed="true") == 0
    assert _gate("pull_request", needed="true", **{job: "failure"}) == 1
    # Skipped though the PR needs it, or though nobody said it does not.
    assert _gate("pull_request", needed="true", **{job: "skipped"}) == 1
    assert _gate("pull_request", needed="", **{job: "skipped"}) == 1
    assert _gate("pull_request", pr_fast_checks="failure", **{job: "skipped"}) == 1
    # Never in the queue, where the job is skipped.
    assert _gate("merge_group") == 0
    condition = _jobs()[f"pr-{name.replace('_', '-')}"]["if"]
    assert condition == f"github.event_name == 'pull_request' && needs.pr-fast-checks.outputs.{name} != 'false'"


def test_the_queue_refuses_a_suite_that_did_not_run():
    assert _gate("merge_group", test_frontend="skipped") == 1


def test_every_place_named_exists():
    named = {p for places, exceptions in ci_scope.CANNOT_AFFECT.values() for p in (*places, *exceptions)}
    assert [p for p in sorted(named) if not (ROOT / p).exists()] == []


def test_the_backend_leaves_out_only_the_places_its_readers_are_found_for():
    places, _ = ci_scope.CANNOT_AFFECT["backend"]
    assert {p.rstrip("/") for p in places} == set(_outside.OUTSIDE)


@pytest.mark.parametrize("rel, reads", [
    ("tests/test_ci_scope.py", True),
    ("tests/test_two_tenant_isolation.py", True),
    ("tests/test_board_counts.py", False),
])
def test_the_readers_are_found_by_what_their_code_names(rel, reads):
    assert _outside.reads_outside(rel) is reads


def test_a_path_in_a_docstring_is_not_a_read():
    assert not _outside._NAMES_IT.search(_outside._code('def f():\n    """See docs/architecture/testing.md."""\n    # runner/ec2/\n'))
    assert _outside._NAMES_IT.search(_outside._code('text = (HERE / "docs" / "x.md").read_text()'))


def test_a_step_is_left_out_only_when_the_script_said_so():
    """An answer that never arrives must run the suite: the gate reads a job of skipped steps as passed."""
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    conditions = [step.get("if", "") for job in jobs.values() for step in job.get("steps", [])]
    asked = [c for c in conditions if "steps.scope.outputs" in c]
    assert asked
    # `fromJSON` of nothing fails the job.
    assert all(re.search(r"steps\.scope\.outputs\.\w+ != 'false'|fromJSON\(steps\.scope", c) for c in asked)


def test_the_nightly_watch_names_a_test_that_reads_out_there_unknown(monkeypatch):
    hooks = []
    monkeypatch.setattr(_outside.sys, "addaudithook", hooks.append)
    watch = _outside.Watch()
    docs, runner = str(ROOT / "docs"), str(ROOT / "runner" / "canopy_acp")
    monkeypatch.setattr(_outside.sys, "path", [runner])

    watch._begin("tests/test_ci_scope.py::test_x")  # a known reader
    hooks[0]("open", (f"{docs}/a.md", "r", 0))
    watch._end()
    watch._begin("tests/test_board_counts.py::test_x")
    hooks[0]("open", (str(ROOT / "apps" / "a.py"), "r", 0))
    hooks[0]("os.listdir", (runner,))  # the import system
    watch._end()
    watch._begin("tests/test_board_counts.py::test_x")
    hooks[0]("open", (f"{docs}/a.md", "r", 0))
    with pytest.raises(AssertionError, match="tests/test_board_counts.py opened"):
        watch._end()
