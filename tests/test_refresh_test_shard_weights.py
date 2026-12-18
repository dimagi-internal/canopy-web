"""`scripts/refresh_test_shard_weights.py`: several CI runs' JUnit reports -> one weight per
test file, the median over the runs that measured it."""
from __future__ import annotations

import importlib.util
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPT = ROOT / "scripts/refresh_test_shard_weights.py"
_spec = importlib.util.spec_from_file_location("refresh_test_shard_weights", _SCRIPT)
weights = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(weights)


def _junit(path: pathlib.Path, cases: list[tuple[str, str, float]]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = "".join(f'<testcase classname="{c}" name="{n}" time="{t}"/>' for c, n, t in cases)
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{rows}</testsuite></testsuites>')
    return path


def test_a_class_or_module_maps_to_its_file():
    assert weights.file_of("tests.test_x.TestY") == "tests/test_x.py"
    assert weights.file_of("apps.a.tests.test_x") == "apps/a/tests/test_x.py"


def test_one_run_sums_its_shards_reports_per_file(tmp_path):
    run = tmp_path / "123"
    _junit(run / "backend-junit-1" / "backend-junit-1.xml",
           [("tests.test_a", "t1", 1.5), ("tests.test_a.TestK", "t2", 2.0)])
    _junit(run / "backend-junit-2" / "backend-junit-2.xml", [("tests.test_b", "t1", 4.0), ("", "collect", 9.0)])
    assert weights.run_seconds(weights.reports_of(str(run))) == {"tests/test_a.py": 3.5, "tests/test_b.py": 4.0}


def test_the_median_run_wins_so_one_slow_run_does_not_move_a_weight():
    runs = [{"tests/test_a.py": 10.0}, {"tests/test_a.py": 11.0}, {"tests/test_a.py": 90.0}]
    assert weights.combine(runs) == {"tests/test_a.py": 11.0}
    assert weights.combine(runs[:2]) == {"tests/test_a.py": 10.5}


def test_a_file_some_runs_lack_is_weighed_by_the_runs_that_ran_it():
    runs = [{"tests/test_a.py": 2.0, "tests/test_new.py": 7.0}, {"tests/test_a.py": 4.0}, {"tests/test_a.py": 3.0}]
    assert weights.combine(runs) == {"tests/test_a.py": 3.0, "tests/test_new.py": 7.0}


def test_each_argument_is_one_run(tmp_path, monkeypatch):
    out = tmp_path / "shard_weights.json"
    monkeypatch.setattr(weights, "OUT", out)
    for i, seconds in enumerate([5.0, 6.0, 60.0]):
        _junit(tmp_path / f"run{i}" / "backend-junit-1" / "r.xml", [("tests.test_a", "t", seconds / 2)])
        _junit(tmp_path / f"run{i}" / "backend-junit-2" / "r.xml", [("tests.test_a", "u", seconds / 2)])
    single = _junit(tmp_path / "one.xml", [("tests.test_b", "t", 1.0)])
    weights.main([str(tmp_path / f"run{i}") for i in range(3)] + [str(single)])
    assert json.loads(out.read_text()) == {"tests/test_a.py": 6.0, "tests/test_b.py": 1.0}
