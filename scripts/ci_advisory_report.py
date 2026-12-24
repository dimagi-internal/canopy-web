"""Turn JUnit reports of the advisory checks into GitHub warnings; a failed check never fails the job.

    python3 scripts/ci_advisory_report.py advisory.xml [more.xml] [--markdown FILE]

`--markdown` also writes the list to FILE (empty when every check passed), for the nightly issue.
"""
from __future__ import annotations

import argparse
import os
import xml.etree.ElementTree as ET
from pathlib import Path


def failures(report: Path) -> list[tuple[str, str]]:
    """Each failed check, as (its name, the first words of why)."""
    found = []
    for case in ET.parse(report).iter("testcase"):
        problem = next((p for p in (case.find("failure"), case.find("error")) if p is not None), None)
        if problem is not None:
            why = (problem.get("message") or problem.text or "").strip()
            found.append((f"{case.get('classname')} › {case.get('name')}", why[:1500]))
    return found


def annotation(name: str, why: str) -> str:
    # GitHub reads one annotation per line, with these three characters escaped.
    text = f"{name}: {why}".replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::warning title=Advisory check (does not block)::{text}"


def markdown(found: list[tuple[str, str]]) -> str:
    return "".join(f"- **{name}**\n\n  ```\n" + "".join(f"  {line}\n" for line in why[:600].splitlines()) + "  ```\n"
                   for name, why in found)


def main(argv: list[str] | None = None) -> int:
    args = argparse.ArgumentParser()
    args.add_argument("reports", nargs="+", type=Path)
    args.add_argument("--markdown", type=Path)
    opts = args.parse_args(argv)
    found = []
    for report in opts.reports:
        if report.exists():
            found += failures(report)
        else:
            # A run that wrote nothing is not a clean one.
            found.append((str(report), "the checks did not run: no report was written"))
    for name, why in found:
        print(annotation(name, why))
    if found and (summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        with open(summary, "a", encoding="utf-8") as out:
            out.write("### Advisory checks: worth fixing, not blocking\n\n" + markdown(found))
    if opts.markdown:
        opts.markdown.write_text(markdown(found), encoding="utf-8")
    print(f"{len(found)} advisory check(s) failed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
