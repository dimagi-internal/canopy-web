"""A review added to a pull request's text after CI has read it is read without anybody re-running CI
(scripts/rerun_access_review.py, .github/workflows/access-review-edited.yml)."""
from __future__ import annotations

import subprocess

import pytest
import yaml

from scripts import access_review
from scripts import rerun_access_review as rerun
from tests._source import ROOT

WORKFLOW = ROOT / ".github/workflows/access-review-edited.yml"
REPO = "repos/o/r"


def _run(status="completed", number=7, **kw):
    return {"id": 1, "status": status, "html_url": "run", "pull_requests": [{"number": number}]} | kw


def _gate(status="completed", **kw):
    return {"id": 11, "name": "Backend tests", "status": status} | kw


@pytest.fixture
def github(monkeypatch):
    """What each look finds, in turn (the last one stays); returns the exit code and the jobs that were run again."""
    def play(*looks, state="open", refuses=0):
        left, posted, refusals = list(looks), [], [None] * refuses
        monkeypatch.setattr(rerun.time, "sleep", lambda seconds: left.pop(0) if len(left) > 1 else None)

        def api(path, *args):
            if "POST" in args:
                if refusals:
                    refusals.pop()
                    raise subprocess.CalledProcessError(1, "gh", stderr="already running")
                posted.append(path)
                return {}
            runs, jobs = left[0]
            if path == f"{REPO}/pulls/7":
                return {"state": state, "head": {"sha": "abc"}}
            if "/workflows/ci.yml/runs?" in path:
                assert "head_sha=abc" in path and "event=pull_request" in path
                return {"workflow_runs": runs}
            assert path.startswith(f"{REPO}/actions/runs/1/jobs?filter=latest")
            return {"jobs": [{"id": 10, "name": "PR fast checks", "status": "completed"}, *jobs]}

        monkeypatch.setattr(rerun, "_api", api)
        return rerun.main(REPO, 7), posted

    return play


AGAIN = [f"{REPO}/actions/jobs/11/rerun"]


@pytest.mark.parametrize("conclusion", ["failure", "success"])
def test_once_ci_has_ended_only_the_required_job_runs_again(github, conclusion):
    """After a pass too: the edit may have taken the review out."""
    assert github(([_run(conclusion=conclusion)], [_gate(conclusion=conclusion)])) == (0, AGAIN)


@pytest.mark.parametrize("runs, jobs", [
    ([], []),                                           # just pushed
    ([_run("queued")], []),
    ([_run("in_progress")], []),                        # the tests it waits for still run
    ([_run("in_progress")], [_gate("queued")]),
    ([_run(conclusion="action_required")], []),         # a fork's, which nobody has let run
])
def test_a_job_yet_to_start_reads_the_new_text_by_itself(github, runs, jobs):
    assert github((runs, jobs)) == (0, [])


@pytest.mark.parametrize("gate", ["in_progress", "completed"])
def test_an_edit_that_comes_as_the_job_reads_the_text_waits_for_the_run_to_end(github, gate):
    assert github(([_run("in_progress")], [_gate(gate)]), ([_run()], [_gate()])) == (0, AGAIN)


def test_a_refused_run_is_asked_for_again_and_one_never_given_is_a_failure(github):
    ended = ([_run()], [_gate()])
    assert github(ended, refuses=2) == (0, AGAIN)
    assert github(ended, refuses=1000) == (1, [])


@pytest.mark.parametrize("jobs, again", [([_gate(conclusion="failure")], AGAIN), ([], [])])
def test_the_summary_says_when_ci_was_cancelled_and_must_be_run_again(github, monkeypatch, tmp_path, jobs, again):
    """The job alone cannot pass then, whatever the text says."""
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    cancelled = {"id": 12, "name": "PR frontend checks", "status": "completed", "conclusion": "cancelled"}
    assert github(([_run(conclusion="cancelled")], [*jobs, cancelled])) == (0, again)
    said = (tmp_path / "summary").read_text()
    assert "PR frontend checks" in said and "gh run rerun 1 --failed" in said
    github(([_run()], [_gate()]))
    assert "cancelled" not in (tmp_path / "summary").read_text().removeprefix(said)


def test_a_closed_pull_request_and_anothers_run_are_left_alone(github):
    assert github(([_run()], [_gate()]), state="closed") == (0, [])
    assert github(([_run(number=8)], [_gate()])) == (0, [])
    assert github(([_run(pull_requests=[])], [_gate()])) == (0, AGAIN)  # GitHub names none for a fork's


def test_it_runs_the_job_the_ruleset_requires():
    ci = yaml.safe_load((ROOT / access_review.WORKFLOW).read_text())
    assert rerun.REQUIRED_CHECK == access_review.REQUIRED_CHECK
    assert rerun.REQUIRED_CHECK in {j.get("name") for j in ci["jobs"].values()}
    assert access_review.WORKFLOW.endswith(f"/{rerun.WORKFLOW}")


def test_the_workflow_starts_and_runs_mains_script_only_with_the_least_rights():
    flow = yaml.safe_load(WORKFLOW.read_text())
    # Not `pull_request_target`: GitHub ended each of its runs here at once, "Startup failure", as on any public repository.
    assert flow[True] == {"pull_request": {"types": ["edited"], "branches": ["main"]}}
    assert flow["permissions"] == {}
    (job,) = flow["jobs"].values()
    assert job["permissions"] == {"actions": "write", "contents": "read", "pull-requests": "read"}
    checkout, step = job["steps"]
    assert checkout["with"] == {"ref": "main", "persist-credentials": False}
    assert "${{" not in step["run"]  # nothing of the pull request becomes shell
    # Not for an edit of the title, or of a text with no review before or after. Both, so a review taken out counts.
    for text in ("changes.body", "pull_request.body", "changes.body.from"):
        assert f"github.event.{text}" in job["if"]
    assert access_review.HEADING in job["if"]
    # A fork's token cannot run a job again: no red check for it.
    assert "github.event.pull_request.head.repo.full_name == github.repository &&" in job["if"]
    # A name of its own: two checks of the required name on one commit, and GitHub's choice is anybody's guess.
    assert job["name"] != access_review.REQUIRED_CHECK
