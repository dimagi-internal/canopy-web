"""The browser suite's verdict in CI, from Playwright's JSON report.

    python3 e2e/ci_report.py e2e-report/results.json --exit-code N [--issues [--dry-run]]

Run after `npx playwright test` (whose exit code is N) in each shard of the browser suite. It:

- decides the job: it FAILS on a test that failed every attempt (unless quarantined), on an
  error outside any test (a server that never started), on a run where nothing ran, or on a
  non-zero exit nothing else explains. A test that failed and then passed (FLAKY) does not fail
  it, nor does a test tagged `@quarantine`, whatever it did;
- writes what happened to the job summary (`$GITHUB_STEP_SUMMARY`; stdout elsewhere), flaky
  and quarantined tests first, and `flaky=true|false` to `$GITHUB_OUTPUT`;
- with `--issues` (the merge queue), files every flaky test, and every quarantined test that
  failed, as ONE open GitHub issue per test, labelled `flaky-test`: opened the first time,
  a comment with this run's link every time after. A failure to reach GitHub is a warning,
  never the verdict. `--dry-run` prints the `gh` commands it would run instead of running
  them (tests/test_e2e_ci_report.py pins them).

Policy and how to quarantine: docs/architecture/testing.md § Browser suite. Standard library
only, so it runs on the bare runner.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys

QUARANTINE = "@quarantine"
LABEL = "flaky-test"
TITLE_PREFIX = "Flaky browser test: "
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def walk(suite, path=()):
    """Every (title path, spec) in a suite, describe blocks included."""
    here = path + ((suite["title"],) if suite.get("title") and not suite["title"].endswith(".ts") else ())
    for spec in suite.get("specs", []):
        yield here, spec
    for child in suite.get("suites", []):
        yield from walk(child, here)


def first_error(results) -> str:
    for r in results:
        for err in r.get("errors") or ([r["error"]] if r.get("error") else []):
            text = ANSI.sub("", err.get("message") or err.get("value") or "").strip()
            if text:
                return text.splitlines()[0][:240]
    return ""


def collect(report):
    """One row per test (spec × project)."""
    rows = []
    for top in report.get("suites", []):
        for path, spec in walk(top):
            # The JSON report stores tags without their "@".
            tags = {"@" + t.lstrip("@") for t in spec.get("tags", [])}
            for t in spec.get("tests", []):
                results = t.get("results", [])
                rows.append({
                    "id": f"{spec['file']} › " + " › ".join(path + (spec["title"],)),
                    "where": f"{spec['file']}:{spec['line']}",
                    "project": t.get("projectName", ""),
                    "status": t.get("status", ""),
                    "quarantined": QUARANTINE in tags,
                    "attempts": len(results),
                    "error": first_error([r for r in results if r.get("status") != "passed"]),
                })
    return rows


def verdict(report, rows, exit_code):
    """(passed, reasons)."""
    reasons = []
    errors = [ANSI.sub("", e.get("message", "")).strip().splitlines()[0][:240]
              for e in report.get("errors", []) if e.get("message")]
    if errors:
        reasons.append("an error outside any test: " + "; ".join(errors))
    blocking = [r for r in rows if r["status"] == "unexpected" and not r["quarantined"]]
    if blocking:
        reasons.append(f"{len(blocking)} test(s) failed every attempt")
    ran = [r for r in rows if r["status"] in ("expected", "flaky", "unexpected")]
    if not ran:
        reasons.append("no test ran")
    quarantined_failed = any(r["status"] == "unexpected" and r["quarantined"] for r in rows)
    if exit_code != 0 and not reasons and not quarantined_failed:
        reasons.append(f"playwright exited {exit_code} with no failed test to explain it")
    return not reasons, reasons


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout


def dry_gh(*args):
    """Print the `gh` command instead of running it; answer as an empty repo would."""
    print("+ gh " + " ".join(shlex.quote(a) for a in args))
    if args[:2] == ("issue", "list"):
        return "[]"
    if args[:2] == ("issue", "create"):
        return "https://github.com/OWNER/REPO/issues/0 (dry run)\n"
    return ""


def file_issues(rows, run_url, gh=gh):
    """One open `flaky-test` issue per test: opened once, commented on every recurrence.

    `gh` runs one `gh` command and returns its stdout (`dry_gh`, or a fake in tests)."""
    todo = [r for r in rows if r["status"] == "flaky" or (r["quarantined"] and r["status"] == "unexpected")]
    if not todo:
        return {}
    links = {}
    try:
        gh("label", "create", LABEL, "--color", "fbca04", "--force",
           "--description", "A browser-suite test that failed and passed on retry (frontend/e2e/ci_report.py)")
        open_issues = json.loads(gh("issue", "list", "--label", LABEL, "--state", "open", "--limit", "500",
                                    "--json", "number,title,url"))
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        print(f"::warning::could not read flaky-test issues: {getattr(e, 'stderr', e)}")
        return {}
    by_title = {i["title"]: i for i in open_issues}
    for r in todo:
        title = TITLE_PREFIX + r["id"]
        what = "failed every attempt while quarantined" if r["status"] == "unexpected" else \
            f"failed, then passed on retry ({r['attempts']} attempts)"
        ref = os.environ.get("GITHUB_REF_NAME", "a run")
        line = f"{f'[{ref}]({run_url})' if run_url else ref}: {what}, `{r['where']}` ({r['project']})."
        if r["error"]:
            line += f"\n\n```\n{r['error']}\n```"
        try:
            if title in by_title:
                gh("issue", "comment", str(by_title[title]["number"]), "--body", "Again in " + line)
                links[r["id"]] = by_title[title]["url"]
            else:
                body = (f"`{r['id']}` is flaky in the browser suite.\n\n"
                        f"First seen in {line}\n\n"
                        "A flaky test does not block the merge queue, so nothing else will make anyone look. "
                        "Find the cause (the trace is in the run's `e2e-report` artifact) and fix it; "
                        "while it is being fixed it may be parked with the `@quarantine` tag, which keeps "
                        "running it without blocking. Each recurrence is a comment here. "
                        "See docs/architecture/testing.md § Browser suite.")
                url = gh("issue", "create", "--title", title, "--label", LABEL, "--body", body).strip()
                links[r["id"]] = url
        except (subprocess.CalledProcessError, OSError) as e:
            print(f"::warning::could not file the flaky-test issue for {r['id']}: {getattr(e, 'stderr', e)}")
    return links


def summary(rows, ok, reasons, links, run_url):
    count = {s: sum(1 for r in rows if r["status"] == s) for s in ("expected", "flaky", "unexpected", "skipped")}
    out = ["## Browser suite", "",
           f"**{'Passed' if ok else 'Failed'}** — {count['expected']} passed, {count['flaky']} flaky, "
           f"{count['unexpected']} failed, {count['skipped']} skipped."]
    out += [f"- {r}" for r in reasons]

    def table(title, picked, note):
        if not picked:
            return []
        lines = ["", f"### {title}", "", note, "", "| Test | Where | Attempts | First error | Issue |",
                 "|---|---|---|---|---|"]
        for r in picked:
            err = r["error"].replace("|", "\\|").replace("`", "'")
            issue = f"[issue]({links[r['id']]})" if r["id"] in links else ""
            lines.append(f"| {r['id']} | `{r['where']}` | {r['attempts']} | {err} | {issue} |")
        return lines

    out += table("Flaky (failed, then passed on retry)",
                 [r for r in rows if r["status"] == "flaky" and not r["quarantined"]],
                 "These do not fail the job. Each has a `flaky-test` issue; the traces are in the "
                 "`e2e-report` artifact.")
    out += table("Failed every attempt (blocking)",
                 [r for r in rows if r["status"] == "unexpected" and not r["quarantined"]],
                 "A test that fails on every attempt is real breakage, or a flake that needs fixing now.")
    out += table("Quarantined (`@quarantine`, never blocking)", [r for r in rows if r["quarantined"]],
                 "Parked while their `flaky-test` issue is fixed. Remove the tag with the fix.")
    if run_url:
        out += ["", f"Run: {run_url}"]
    return "\n".join(out) + "\n"


def main(argv=None, run_gh=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("report")
    p.add_argument("--exit-code", type=int, default=0, help="playwright's exit code")
    p.add_argument("--issues", action="store_true", help="file flaky tests as GitHub issues")
    p.add_argument("--dry-run", action="store_true", help="with --issues: print the gh commands, run none")
    a = p.parse_args(argv)
    run_gh = run_gh or (dry_gh if a.dry_run else gh)

    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repo, run_id = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_RUN_ID")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else ""
    try:
        with open(a.report) as f:
            report = json.load(f)
    except (OSError, ValueError) as e:
        report = {"errors": [{"message": f"no Playwright report at {a.report}: {e}"}]}

    rows = collect(report)
    ok, reasons = verdict(report, rows, a.exit_code)
    links = file_issues(rows, run_url, gh=run_gh) if a.issues else {}
    text = summary(rows, ok, reasons, links, run_url)

    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a") as f:
            f.write(text)
    print(text)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"flaky={'true' if any(r['status'] == 'flaky' for r in rows) else 'false'}\n")
    for r in rows:
        if r["status"] == "flaky":
            file, line = r["where"].rsplit(":", 1)
            print(f"::warning file=frontend/e2e/{file},line={line}"
                  f"::Flaky (passed on retry): {r['id']}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
