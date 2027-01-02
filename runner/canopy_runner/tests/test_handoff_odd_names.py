"""Names that are not UTF-8 travel as they are, and a packer that hits what nobody foresaw says so."""
from __future__ import annotations

import json
import sys

import pytest

from canopy_runner import handoff
from tests.test_handoff import git, origin, target_worktree  # noqa: F401 — fixtures

ODD = b"caf\xe9.txt".decode("utf-8", "surrogateescape")


@pytest.mark.not_on_windows("its file systems take only Unicode names")
@pytest.mark.skipif(sys.platform != "linux", reason="its file systems take only Unicode names")
def test_a_name_that_is_not_utf8_is_packed_and_restored(origin, tmp_path):  # noqa: F811
    wt = target_worktree(origin, tmp_path, "session")
    (wt / ODD).write_text("new\n")
    (wt / "naïve ✅.txt").write_text("fine\n")
    archive, m = handoff.capture(wt, prove=True)
    assert m["proof"]["ok"], m["proof"]
    json.dumps(m, ensure_ascii=False).encode()      # canopy-web's database would refuse it otherwise
    assert sorted(m["untracked_files"]) == ["caf?.txt", "naïve ✅.txt"]
    there = target_worktree(origin, tmp_path, "target")
    report = handoff.restore(there, archive)
    assert report["ok"] and (there / ODD).read_text() == "new\n"


@pytest.mark.not_on_windows("its file systems take only Unicode names")
@pytest.mark.skipif(sys.platform != "linux", reason="its file systems take only Unicode names")
def test_a_tracked_name_and_a_branch_that_are_not_utf8(origin, tmp_path):  # noqa: F811
    wt = target_worktree(origin, tmp_path, "session")
    git(wt, "checkout", "-q", "-b", b"b\xe9".decode("utf-8", "surrogateescape"))
    (wt / ODD).write_text("one\n")
    git(wt, "add", ".")
    git(wt, "commit", "-q", "-m", "never pushed")
    (wt / ODD).write_text("two\n")
    archive, m = handoff.capture(wt, prove=True)
    assert m["proof"]["ok"] and m["branch"] == "b?", m
    there = target_worktree(origin, tmp_path, "target")
    assert handoff.restore(there, archive)["ok"] and (there / ODD).read_text() == "two\n"


def test_what_nobody_foresaw_is_still_an_answer(origin, tmp_path, monkeypatch):  # noqa: F811
    wt = target_worktree(origin, tmp_path, "session")
    monkeypatch.setattr(handoff, "_capture_one", lambda *a, **k: {}["gone"])
    handoff.pack_into(str(tmp_path), str(wt), "", False)
    assert json.loads((tmp_path / "pack.json").read_text()) == {"error": "KeyError: 'gone'"}
