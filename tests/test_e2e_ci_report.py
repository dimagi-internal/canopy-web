"""frontend/e2e/ci_report.py, the verdict of each browser-suite shard, on synthetic Playwright
JSON reports: which runs fail the job, what the job summary says, and the exact `gh` commands
it runs to file a flaky test (one open `flaky-test` issue per test, a comment on a recurrence).
Policy: docs/architecture/testing.md § Browser suite."""
from __future__ import annotations

import importlib.util
import json
import pathlib

import pytest

_PATH = pathlib.Path(__file__).resolve().parent.parent / "frontend" / "e2e" / "ci_report.py"
RUN_URL = "https://github.com/dimagi-internal/canopy-web/actions/runs/42"
FLAKY_TITLE = "Flaky browser test: chat-runner.spec.ts › chat with a runner › reply arrives once"


@pytest.fixture(scope="module")
def cr():
    spec = importlib.util.spec_from_file_location("e2e_ci_report", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def github_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "dimagi-internal/canopy-web")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_REF_NAME", "gh-readonly-queue/main/pr-1")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output.txt"))


def result(status, message=None):
    r = {"status": status, "errors": []}
    if message:
        r["error"] = {"message": message}
        r["errors"] = [{"message": message}]
    return r


def spec(title, status, results, line=10, tags=()):
    return {"title": title, "file": "chat-runner.spec.ts", "line": line, "tags": list(tags),
            "tests": [{"projectName": "desktop", "status": status, "results": results}]}


def report(*specs, errors=()):
    """A Playwright JSON report: a file suite holding one describe block."""
    return {"suites": [{"title": "chat-runner.spec.ts", "file": "chat-runner.spec.ts", "specs": [],
                        "suites": [{"title": "chat with a runner", "file": "chat-runner.spec.ts",
                                    "specs": list(specs)}]}],
            "errors": [{"message": m} for m in errors]}


PASS = spec("reply arrives once", "expected", [result("passed")])
FLAKY = spec("reply arrives once", "flaky",
             [result("failed", "\x1b[31mError: expect(locator).toBeVisible() failed\x1b[39m\nmore"),
              result("passed")])
HARD = spec("stop ends a turn", "unexpected",
            [result("failed", "Timeout 30000ms exceeded"), result("failed", "Timeout 30000ms exceeded")], line=99)
QUARANTINED = spec("history survives a reload", "unexpected",
                   [result("failed", "boom"), result("failed", "boom")], line=150, tags=["quarantine"])


class FakeGh:
    """Records each `gh` command; answers `issue list` with the given open issues."""

    def __init__(self, open_issues=()):
        self.calls = []
        self.open_issues = list(open_issues)

    def __call__(self, *args):
        self.calls.append(list(args))
        if args[:2] == ("issue", "list"):
            return json.dumps(self.open_issues)
        if args[:2] == ("issue", "create"):
            return "https://github.com/dimagi-internal/canopy-web/issues/7\n"
        return ""


def run(cr, tmp_path, rep, exit_code=0, issues=True, gh=None):
    path = tmp_path / "results.json"
    if rep is not None:
        path.write_text(json.dumps(rep))
    gh = gh or FakeGh()
    argv = [str(path), "--exit-code", str(exit_code)] + (["--issues"] if issues else [])
    code = cr.main(argv, run_gh=gh)
    return code, (tmp_path / "summary.md").read_text(), gh.calls, (tmp_path / "output.txt").read_text()


LABEL_CREATE = ["label", "create", "flaky-test", "--color", "fbca04", "--force", "--description",
                "A browser-suite test that failed and passed on retry (frontend/e2e/ci_report.py)"]
ISSUE_LIST = ["issue", "list", "--label", "flaky-test", "--state", "open", "--limit", "500",
              "--json", "number,title,url"]


def test_all_pass_passes_and_files_nothing(cr, tmp_path):
    code, text, calls, out = run(cr, tmp_path, report(PASS))
    assert code == 0
    assert "**Passed** — 1 passed, 0 flaky, 0 failed, 0 skipped." in text
    assert "### " not in text
    assert calls == []
    assert out == "flaky=false\n"


def test_flaky_passes_and_opens_one_issue(cr, tmp_path, capsys):
    code, text, calls, out = run(cr, tmp_path, report(FLAKY), exit_code=0)
    assert code == 0
    assert "**Passed** — 0 passed, 1 flaky, 0 failed, 0 skipped." in text
    assert "### Flaky (failed, then passed on retry)" in text
    # The ANSI colour codes are gone and only the first line of the error is kept.
    assert "| Error: expect(locator).toBeVisible() failed |" in text
    assert "[issue](https://github.com/dimagi-internal/canopy-web/issues/7)" in text
    assert out == "flaky=true\n"
    assert calls[:2] == [LABEL_CREATE, ISSUE_LIST]
    assert len(calls) == 3
    create = calls[2]
    assert create[:6] == ["issue", "create", "--title", FLAKY_TITLE, "--label", "flaky-test"]
    assert create[6] == "--body"
    assert f"First seen in [gh-readonly-queue/main/pr-1]({RUN_URL}): failed, then passed on retry " \
           "(2 attempts), `chat-runner.spec.ts:10` (desktop)." in create[7]
    assert "docs/architecture/testing.md § Browser suite" in create[7]
    assert "::warning file=frontend/e2e/chat-runner.spec.ts,line=10::Flaky (passed on retry)" \
        in capsys.readouterr().out


def test_flaky_again_comments_on_the_open_issue_instead_of_a_second(cr, tmp_path):
    gh = FakeGh(open_issues=[{"number": 7, "title": FLAKY_TITLE,
                              "url": "https://github.com/dimagi-internal/canopy-web/issues/7"},
                             {"number": 8, "title": "Flaky browser test: other", "url": "u8"}])
    code, text, calls, _ = run(cr, tmp_path, report(FLAKY), gh=gh)
    assert code == 0
    assert calls[:2] == [LABEL_CREATE, ISSUE_LIST]
    assert len(calls) == 3
    assert calls[2][:3] == ["issue", "comment", "7"]
    assert calls[2][3] == "--body"
    assert calls[2][4].startswith(f"Again in [gh-readonly-queue/main/pr-1]({RUN_URL}): failed, then passed")
    assert not any(c[:2] == ["issue", "create"] for c in calls)
    assert "[issue](https://github.com/dimagi-internal/canopy-web/issues/7)" in text


def test_hard_fail_fails_and_files_nothing(cr, tmp_path):
    code, text, calls, out = run(cr, tmp_path, report(PASS, HARD), exit_code=1)
    assert code == 1
    assert "**Failed** — 1 passed, 0 flaky, 1 failed, 0 skipped." in text
    assert "- 1 test(s) failed every attempt" in text
    assert "### Failed every attempt (blocking)" in text
    assert "`chat-runner.spec.ts:99` | 2 | Timeout 30000ms exceeded |" in text
    assert calls == []
    assert out == "flaky=false\n"


def test_quarantined_fail_passes_and_is_filed(cr, tmp_path):
    # Playwright exits 1 for the quarantined failure; the verdict lets it through.
    code, text, calls, _ = run(cr, tmp_path, report(PASS, QUARANTINED), exit_code=1)
    assert code == 0
    assert "**Passed** — 1 passed, 0 flaky, 1 failed, 0 skipped." in text
    assert "### Quarantined (`@quarantine`, never blocking)" in text
    assert "### Failed every attempt (blocking)" not in text
    assert calls[:2] == [LABEL_CREATE, ISSUE_LIST]
    assert calls[2][:4] == ["issue", "create", "--title",
                            "Flaky browser test: chat-runner.spec.ts › chat with a runner › history survives a reload"]
    assert "failed every attempt while quarantined" in calls[2][7]


def test_no_tests_ran_fails(cr, tmp_path):
    code, text, calls, _ = run(cr, tmp_path, report())
    assert code == 1
    assert "**Failed** — 0 passed" in text
    assert "- no test ran" in text
    assert calls == []


def test_error_outside_any_test_fails(cr, tmp_path):
    rep = report(PASS, errors=["\x1b[31mError: Timed out waiting 300000ms from config.webServer.\x1b[39m\nstack"])
    code, text, _, _ = run(cr, tmp_path, rep, exit_code=1)
    assert code == 1
    assert "- an error outside any test: Error: Timed out waiting 300000ms from config.webServer." in text


def test_missing_report_fails(cr, tmp_path):
    code, text, calls, _ = run(cr, tmp_path, None, exit_code=1)
    assert code == 1
    assert "an error outside any test: no Playwright report at" in text
    assert "- no test ran" in text
    assert calls == []


def test_unexplained_nonzero_exit_fails(cr, tmp_path):
    code, text, _, _ = run(cr, tmp_path, report(PASS), exit_code=1)
    assert code == 1
    assert "- playwright exited 1 with no failed test to explain it" in text


def test_issues_only_with_the_flag(cr, tmp_path):
    code, _, calls, _ = run(cr, tmp_path, report(FLAKY), issues=False)
    assert code == 0
    assert calls == []


def test_github_unreachable_is_a_warning_not_the_verdict(cr, tmp_path, capsys):
    import subprocess

    def broken(*args):
        raise subprocess.CalledProcessError(1, ["gh", *args], stderr="HTTP 403: Resource not accessible")

    path = tmp_path / "results.json"
    path.write_text(json.dumps(report(FLAKY)))
    assert cr.main([str(path), "--issues"], run_gh=broken) == 0
    assert "::warning::could not read flaky-test issues: HTTP 403" in capsys.readouterr().out


def test_dry_run_prints_the_gh_commands_and_runs_none(cr, tmp_path, capsys, monkeypatch):
    def no_subprocess(*a, **k):
        raise AssertionError("a dry run ran a command")

    monkeypatch.setattr(cr.subprocess, "run", no_subprocess)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(report(FLAKY)))
    assert cr.main([str(path), "--issues", "--dry-run"]) == 0
    printed = capsys.readouterr().out
    assert "+ gh label create flaky-test --color fbca04 --force" in printed
    assert "+ gh issue list --label flaky-test --state open" in printed
    assert f"+ gh issue create --title '{FLAKY_TITLE}' --label flaky-test --body" in printed


def test_without_a_run_url_the_issue_names_the_ref_unlinked(cr, tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_RUN_ID")
    _, _, calls, _ = run(cr, tmp_path, report(FLAKY))
    assert "First seen in gh-readonly-queue/main/pr-1: failed, then passed" in calls[2][7]
