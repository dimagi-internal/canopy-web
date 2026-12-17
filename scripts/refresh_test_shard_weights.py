"""Refresh tests/fixtures/shard_weights.json: each backend test file's measured seconds.

    uv run python scripts/refresh_test_shard_weights.py junit-1.xml junit-2.xml junit-3.xml ...

The inputs are JUnit reports of whole-suite runs (`pytest --junitxml=...`; the CI job's
`backend-junit-*` artifacts are one set). A file's weight is its total test time, averaged
over the runs that ran it. The root conftest splits the suite into CI shards by these
weights before collecting; a file with no weight gets the median, so the file only tunes
the balance and a stale one never drops a test. Refresh when a shard runs well behind
the others.
"""
from __future__ import annotations

import collections
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "shard_weights.json"


def file_of(classname: str) -> str:
    """`tests.test_x.TestY` / `apps.a.tests.test_x` -> the test file's repo path."""
    parts = classname.split(".")
    while parts and not (parts[-1].startswith("test_") or parts[-1].endswith("_tests") or parts[-1] == "tests"):
        parts.pop()
    return "/".join(parts) + ".py"


def main(paths: list[str]) -> None:
    runs: dict[str, list[float]] = collections.defaultdict(list)
    for path in paths:
        per_file: collections.Counter[str] = collections.Counter()
        for case in ET.parse(path).iter("testcase"):
            if not case.get("classname"):
                continue
            per_file[file_of(case.get("classname", ""))] += float(case.get("time") or 0)
        for name, seconds in per_file.items():
            runs[name].append(seconds)
    weights = {name: round(sum(s) / len(s), 1) for name, s in sorted(runs.items())}
    OUT.write_text(json.dumps(weights, indent=0, sort_keys=True) + "\n")
    print(f"{len(weights)} files, {sum(weights.values()):.0f} s -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1:])
