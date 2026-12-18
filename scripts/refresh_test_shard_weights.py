"""Refresh tests/fixtures/shard_weights.json: each backend test file's measured seconds.

The usual refresh, from the last ten green merge-queue runs (needs `gh`, signed in):

    uv run python scripts/refresh_test_shard_weights.py --from-ci 10

Or from JUnit reports already on disk. Each argument is ONE whole-suite run: a directory
(every `*.xml` under it, e.g. one `gh run download <id> -p 'backend-junit-*' -D runs/<id>`)
or a single XML file:

    uv run python scripts/refresh_test_shard_weights.py runs/50371655948 runs/50367999806 ...

A file's weight is the MEDIAN of its per-run totals, over the runs that ran it. One run is
noisy (a slow runner, a cold cache, `-p randomly` moving a module fixture's setup from one
test to another), and the median of several ignores a single outlier. The median is taken
per file, not per test: with a random order, a file's one-off setup lands on a different
test each run, so per-test medians would drop it. A file no run measured gets no entry;
the root conftest weighs it at the median of the measured files, so the weights only
tune the balance and a stale file never drops a test. Refresh when a shard runs well
behind the others (`docs/architecture/testing.md` § CI).
"""
from __future__ import annotations

import argparse
import collections
import json
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "fixtures" / "shard_weights.json"
REPO = "dimagi-internal/canopy-web"
ARTIFACTS = "backend-junit-*"


def file_of(classname: str) -> str:
    """`tests.test_x.TestY` / `apps.a.tests.test_x` -> the test file's repo path."""
    parts = classname.split(".")
    while parts and not (parts[-1].startswith("test_") or parts[-1].endswith("_tests") or parts[-1] == "tests"):
        parts.pop()
    return "/".join(parts) + ".py"


def run_seconds(xml_paths: list[Path]) -> dict[str, float]:
    """One run's seconds per test file, summed over its reports (one per shard)."""
    per_file: collections.Counter[str] = collections.Counter()
    for path in xml_paths:
        for case in ET.parse(path).iter("testcase"):
            if case.get("classname"):
                per_file[file_of(case.get("classname", ""))] += float(case.get("time") or 0)
    return dict(per_file)


def combine(runs: list[dict[str, float]]) -> dict[str, float]:
    """Each file's median seconds over the runs that measured it."""
    seen: dict[str, list[float]] = collections.defaultdict(list)
    for run in runs:
        for name, seconds in run.items():
            seen[name].append(seconds)
    return {name: round(statistics.median(s), 1) for name, s in sorted(seen.items())}


def reports_of(arg: str) -> list[Path]:
    path = Path(arg)
    return sorted(path.rglob("*.xml")) if path.is_dir() else [path]


def download(count: int, into: Path) -> list[str]:
    """The `backend-junit-*` artifacts of the last `count` green merge-queue runs, one
    directory per run. A run without the artifacts (expired, or from before they were
    uploaded) is skipped."""
    ids = json.loads(subprocess.run(
        ["gh", "run", "list", "-R", REPO, "--workflow", "ci.yml", "--event", "merge_group",
         "--status", "success", "-L", str(count), "--json", "databaseId"],
        check=True, capture_output=True, text=True).stdout)
    dirs = []
    for run in ids:
        target = into / str(run["databaseId"])
        got = subprocess.run(["gh", "run", "download", str(run["databaseId"]), "-R", REPO,
                              "-p", ARTIFACTS, "-D", str(target)], capture_output=True, text=True)
        if got.returncode or not reports_of(str(target)):
            print(f"skip run {run['databaseId']}: no {ARTIFACTS} artifacts", file=sys.stderr)
            continue
        dirs.append(str(target))
    return dirs


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="*", help="one whole-suite run each: a directory of JUnit XML, or one XML")
    parser.add_argument("--from-ci", type=int, metavar="N", help="download the last N green merge-queue runs")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory() as tmp:
        sources = list(args.runs) + (download(args.from_ci, Path(tmp)) if args.from_ci else [])
        if not sources:
            parser.error("no runs: pass run directories / JUnit files, or --from-ci N")
        weights = combine([run_seconds(reports_of(s)) for s in sources])
    OUT.write_text(json.dumps(weights, indent=0, sort_keys=True) + "\n")
    print(f"{len(sources)} runs, {len(weights)} files, {sum(weights.values()):.0f} s -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1:])
