"""A fleet's tree key slots (`fleet_slots.py`, used by `fleet.sh up --runners`): pinned,
never dropped without --remove-tree, and a slot freed in one run never given to another
tree in that run (it would be the removed tree's very KMS key)."""
from __future__ import annotations

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import fleet_slots  # noqa: E402


def test_trees_keep_their_slots_and_new_ones_take_free_ones():
    out = fleet_slots.pin({"Runner2": "b"}, ["c", "b"], given=True, remove=set())
    assert out == {"Runner1": "c", "Runner2": "b", "Runner3": "", "Runner4": ""}


def test_dropping_a_tree_needs_remove_tree():
    with pytest.raises(SystemExit):
        fleet_slots.pin({"Runner1": "b"}, ["c"], given=True, remove=set())


def test_a_slot_freed_in_this_run_is_never_another_trees_in_this_run():
    out = fleet_slots.pin({"Runner1": "b"}, ["c"], given=True, remove={"b"})
    assert out["Runner1"] == "" and out["Runner2"] == "c"
    full = {f"Runner{i}": t for i, t in enumerate("bxyz", 1)}
    with pytest.raises(SystemExit, match="Run again"):
        fleet_slots.pin(full, ["x", "y", "z", "c"], given=True, remove={"b"})
    # The next run: the slot is free (its key left the stack), and a new key is made there.
    assert fleet_slots.pin({**full, "Runner1": ""}, ["x", "y", "z", "c"], given=True,
                           remove=set())["Runner1"] == "c"
