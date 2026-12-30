"""Which failed runner releases are re-run (`scripts/retry_runner_release.py`)."""
from __future__ import annotations

import json
import os
import subprocess

import pytest
import yaml

from scripts import retry_runner_release as retry
from scripts.retry_runner_release import MAX_ATTEMPTS, failed_jobs, verdict
from tests._source import ROOT

WORKFLOWS = ROOT / ".github/workflows"

NO_MACHINE = ["The job was not acquired by Runner of type hosted even after multiple attempts",
              "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."]
BROKEN = ["Process completed with exit code 1."]


def _run(**kw):
    return {"status": "completed", "conclusion": "failure", "run_attempt": 1} | kw


def test_a_release_github_had_no_machine_for_is_re_run():
    assert verdict(_run(), [NO_MACHINE])[0]


@pytest.mark.parametrize("run, failed", [
    (None, []),
    (_run(status="in_progress", conclusion=None), []),
    (_run(conclusion="success"), []),
    (_run(conclusion="cancelled"), []),
    (_run(), []),
    (_run(), [BROKEN]),
    (_run(), [NO_MACHINE[1:]]),
    (_run(run_attempt=MAX_ATTEMPTS), [NO_MACHINE]),
])
def test_anything_else_is_left_alone(run, failed):
    assert not verdict(run, failed)[0]


def test_a_job_that_never_ran_is_tried_again_beside_one_that_failed():
    """Or a broken Windows build would leave every Mac without a release too."""
    assert verdict(_run(), [NO_MACHINE, BROKEN])[0]


def test_a_skipped_smoke_test_is_not_a_failure():
    jobs = [{"conclusion": c} for c in ("success", "skipped", "failure", "timed_out", None)]
    assert [j["conclusion"] for j in failed_jobs(jobs)] == ["failure", "timed_out"]


@pytest.fixture
def looks(monkeypatch):
    """What each look at the newest release finds, in turn; and what was done."""
    done = {"slept": [], "rerun": []}

    def script(*found):
        left = list(found)
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        monkeypatch.setattr(retry, "_look", lambda repo: (left.pop(0) if len(left) > 1 else left[0]))
        monkeypatch.setattr(retry.time, "sleep", done["slept"].append)
        monkeypatch.setattr(retry.subprocess, "run", lambda cmd, **kw: done["rerun"].append(cmd[-1]))
        return done
    return script


def _found(status="completed", again=True, id=1):
    return ({"id": id, "status": status, "html_url": "u"}, again, "why")


def test_a_release_that_asks_for_its_own_retry_is_waited_for(looks):
    done = looks(_found("in_progress", False), _found("in_progress", False), _found())
    retry.main(["--wait"])
    assert done == {"slept": [retry.LOOK, retry.LOOK, retry.PAUSE],
                    "rerun": ["repos/o/r/actions/runs/1/rerun-failed-jobs"]}


def test_a_newer_release_that_came_during_the_pause_is_not_retried(looks):
    done = looks(_found(), _found("in_progress", False, id=2))
    retry.main(["--wait"])
    assert done["rerun"] == []


def test_a_release_that_only_failed_is_not_paused_for(looks):
    done = looks(_found(again=False))
    retry.main(["--wait"])
    assert done == {"slept": [], "rerun": []}


def test_the_schedule_does_not_wait(looks):
    done = looks(_found())
    retry.main([])
    assert done["slept"] == [] and len(done["rerun"]) == 1


# -- the release itself: every platform on its own -------------------------------------------------

ARM, INTEL, WINDOWS = "macos-arm64", "macos-x86_64", "windows-x86_64"


def _jobs(name="runner-release.yml"):
    return yaml.safe_load((WORKFLOWS / name).read_text())["jobs"]


def _needs(jobs, name) -> set:
    said = jobs[name].get("needs") or []
    first = {said} if isinstance(said, str) else set(said)
    return first.union(*(_needs(jobs, n) for n in first)) if first else first


def test_no_platform_waits_for_another():
    jobs = _jobs()
    ends = {ARM: ARM, INTEL: INTEL, WINDOWS: "smoke-windows"}
    for platform, end in ends.items():
        others = {e for p, e in ends.items() if p != platform}
        assert not _needs(jobs, end) & others, platform
        assert "strategy" not in jobs[end], "jobs of one matrix share one result"
        assert f"needs.{end}.result == 'success'" in jobs["publish"]["if"]
    assert "strategy" not in str(_jobs("runner-release-macos.yml"))


def test_an_incomplete_release_asks_for_its_retry():
    job = _jobs()["retry"]
    assert set(job["needs"]) == set(_jobs()) - {"retry"}
    assert "gh workflow run runner-release-retry.yml" in job["steps"][-1]["run"]
    inputs = yaml.safe_load((WORKFLOWS / "runner-release-retry.yml").read_text())[True]["workflow_dispatch"]["inputs"]
    assert "wait" in inputs


def _step(name: str) -> str:
    return next(s["run"] for s in _jobs()["publish"]["steps"] if s.get("name") == name)


SHA, REPO = "f" * 40, 7


def _record(run, platforms, *, branch="main", repo=REPO, sha=SHA, expired=False, at="2026-12-30T01:00:00Z"):
    """What a run says it published, as GitHub lists it, and the file in it."""
    return {"name": f"published-{sha}", "expired": expired, "created_at": at, "platforms": " ".join(platforms),
            "workflow_run": {"id": run, "head_branch": branch, "repository_id": REPO, "head_repository_id": repo}}


GH = """#!/usr/bin/env python3
import json, os, pathlib, re, subprocess, sys
a = sys.argv[1:]
rows = json.loads(os.environ["RECORDS"])
if rows is None:
    sys.exit("HTTP 502")
if a[0] == "api":
    name = re.search(r"[?&]name=([^&]+)", a[1]).group(1)
    page = {"artifacts": [r for r in rows if r["name"] == name]}
    sys.exit(subprocess.run(["jq", "-r", a[a.index("--jq") + 1]], input=json.dumps(page), text=True).returncode)
assert a[:2] == ["run", "download"], a
row = next(r for r in rows if str(r["workflow_run"]["id"]) == a[2] and r["name"] == a[a.index("-n") + 1])
out = pathlib.Path(a[a.index("-D") + 1])
out.mkdir()
(out / "platforms.txt").write_text(row["platforms"] + "\\n")
"""


def _decide(tmp_path, *, ready: tuple, records=(), force=False) -> tuple[int, str, str]:
    """Run the publish job's own step against a stand-in for GitHub: its exit code, its answer and what it said."""
    (tmp_path / "runner").symlink_to(ROOT / "runner")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/gh").write_text(GH)
    (tmp_path / "bin/gh").chmod(0o755)
    out = tmp_path / "out"
    out.write_text("")
    ran = subprocess.run(["bash", "-e", "-c", _step("Decide what to publish")], cwd=tmp_path, text=True,
                         capture_output=True, env=os.environ | {
        "PATH": f"{tmp_path}/bin:{os.environ['PATH']}", "RECORDS": json.dumps(None if records is None else list(records)),
        "SHA": SHA, "GITHUB_REPOSITORY": "o/r", "GITHUB_RUN_ATTEMPT": "1", "READY": "  ".join(ready),
        "GITHUB_OUTPUT": str(out), "FORCE_INPUT": str(force).lower()})
    return ran.returncode, out.read_text().strip(), ran.stdout + ran.stderr


ALL = (ARM, INTEL, WINDOWS)


@pytest.mark.parametrize("before, ready, step", [
    (None, (WINDOWS,), "publish"),
    ((WINDOWS,), (INTEL, WINDOWS), "replace"),       # one of the two missing came: say so now
    ((INTEL, WINDOWS), ALL, "replace"),              # also in another run, after a change to the workflow alone
    (None, ALL, "replace"),                          # over a partial release from before there was a record of it
    ((INTEL, WINDOWS), (INTEL, WINDOWS), "skip"),    # still no machine
    ((INTEL, WINDOWS), (ARM, WINDOWS), "skip"),      # all jobs re-run, and another failed
    (ALL, ALL, "skip"),
])
def test_a_release_is_replaced_only_with_more_platforms(tmp_path, before, ready, step):
    records = [] if before is None else [_record(1, before)]
    assert _decide(tmp_path, records=records, ready=ready)[:2] == (0, f"step={step}")


def test_the_newest_record_on_main_is_the_one_believed(tmp_path):
    late = "2026-12-30T09:00:00Z"
    records = [
        _record(1, (WINDOWS,)), _record(2, (INTEL, WINDOWS), at="2026-12-30T02:00:00Z"),
        _record(3, ALL, at=late, branch="feature"), _record(4, ALL, at=late, repo=99),  # a pull request, a fork's main
        _record(5, ALL, at=late, expired=True), _record(6, ALL, at=late, sha="e" * 40),
    ]
    code, step, said = _decide(tmp_path, records=records, ready=(INTEL, WINDOWS))
    assert (code, step) == (0, "step=skip") and f"Out now: {INTEL} {WINDOWS}" in said


def test_with_no_answer_about_what_is_out_nothing_is_published(tmp_path):
    code, step, _ = _decide(tmp_path, records=None, ready=ALL)
    assert code != 0 and step == ""


@pytest.mark.parametrize("before, ready, step", [
    (ALL, ALL, "replace"),
    ((WINDOWS,), (WINDOWS,), "replace"),
    (None, (WINDOWS,), "publish"),                   # nobody knows what is out: never over it
])
def test_force_replaces_what_it_has_all_of(tmp_path, before, ready, step):
    records = [] if before is None else [_record(1, before)]
    assert _decide(tmp_path, records=records, ready=ready, force=True)[:2] == (0, f"step={step}")


def test_force_does_not_take_away_a_platform_that_is_out(tmp_path):
    code, step, said = _decide(tmp_path, records=[_record(1, ALL)], ready=(INTEL, WINDOWS), force=True)
    assert code != 0 and step == "" and f"::error::{SHA} is out for {ARM}" in said


def test_what_was_published_is_recorded_under_the_name_it_is_looked_up_by():
    publish = _jobs()["publish"]
    kept = next(s["with"] for s in publish["steps"] if "platforms.txt" in str(s.get("with")))
    assert kept["name"] == "published-${{ needs.resolve.outputs.sha }}" and kept["retention-days"] == 90
    assert publish["permissions"]["actions"] == "read"
