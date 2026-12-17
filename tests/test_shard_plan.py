"""CI's backend shards (`PYTEST_SHARD`, root conftest): every test file in exactly one shard,
and the shards close to even by measured seconds."""
from __future__ import annotations

import pathlib

import conftest

ROOT = pathlib.Path(__file__).resolve().parents[1]


def test_every_test_file_is_in_exactly_one_shard():
    files = conftest._shard_plan(ROOT)
    plan = conftest._shard_of(files, 3)
    assert set(plan) == set(files)
    assert set(plan.values()) == {0, 1, 2}
    assert "tests/test_shard_plan.py" in files
    assert not any(f.startswith(("frontend/", "packages/", "runner/", "sdk/", "deploy/")) for f in files)


def test_the_split_is_even_by_weight():
    files = conftest._shard_plan(ROOT)
    load = [0.0, 0.0, 0.0]
    for path, shard in conftest._shard_of(files, 3).items():
        load[shard] += files[path]
    assert max(load) <= 1.05 * (sum(load) / 3), load


def test_the_split_is_the_same_whatever_order_the_files_come_in():
    files = {"tests/test_a.py": 5.0, "tests/test_b.py": 5.0, "tests/test_c.py": 1.0, "apps/x/tests/test_d.py": 3.0}
    shuffled = dict(reversed(list(files.items())))
    assert conftest._shard_of(files, 2) == conftest._shard_of(shuffled, 2)
