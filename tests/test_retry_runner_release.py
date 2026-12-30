"""Which failed runner releases are re-run (`scripts/retry_runner_release.py`)."""
from __future__ import annotations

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


def _decide(tmp_path, *, attempt: int, ready: tuple, before: tuple = (), force=False) -> str:
    """Run the publish job's own step."""
    (tmp_path / "published").mkdir(exist_ok=True)
    (tmp_path / "published/platforms.txt").write_text(" ".join(before))
    (tmp_path / "runner").exists() or (tmp_path / "runner").symlink_to(ROOT / "runner")
    out = tmp_path / "out"
    out.write_text("")
    subprocess.run(["bash", "-e", "-c", _step("Decide what to publish")], cwd=tmp_path, check=True, env=os.environ | {
        "GITHUB_RUN_ATTEMPT": str(attempt), "READY": " ".join(ready), "GITHUB_OUTPUT": str(out),
        "FORCE_INPUT": str(force).lower()})
    return out.read_text().strip()


@pytest.mark.parametrize("attempt, before, ready, step", [
    (1, (), (WINDOWS,), "publish"),
    (1, (), (ARM, INTEL, WINDOWS), "publish"),
    (2, (WINDOWS,), (INTEL, WINDOWS), "replace"),            # one of the two missing came: say so now
    (3, (INTEL, WINDOWS), (ARM, INTEL, WINDOWS), "replace"),
    (2, (INTEL, WINDOWS), (INTEL, WINDOWS), "skip"),         # still no machine
    (2, (INTEL, WINDOWS), (ARM, WINDOWS), "skip"),           # all jobs re-run, and another failed
    (2, (), (WINDOWS,), "publish"),                          # nothing had passed before
])
def test_a_re_run_replaces_the_release_only_with_more_platforms(tmp_path, attempt, before, ready, step):
    assert _decide(tmp_path, attempt=attempt, before=before, ready=ready) == f"step={step}"


def test_a_dispatch_with_force_replaces_it(tmp_path):
    assert _decide(tmp_path, attempt=1, ready=(WINDOWS,), force=True) == "step=replace"
