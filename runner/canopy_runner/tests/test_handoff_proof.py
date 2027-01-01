"""A snapshot nobody unpacks soon is unpacked where it was packed, before its source may go
(`handoff.proof_of`). Real git; the "remote" cannot be reached while it is tried."""
from __future__ import annotations

import io
import json
import tarfile

import pytest

from canopy_runner import handoff
from tests.test_handoff import clone, dirty_source, git, origin, plain_folder  # noqa: F401 — fixtures
from tests.test_handoff_clones import beside, reachable, session  # noqa: F401 — fixtures


def edited(archive: bytes, drop=(), **put) -> bytes:
    """`archive` without the members in `drop`, and with those in `put` replaced."""
    members = {n: d for n, d in handoff._members(archive).items() if n not in drop} | put
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_a_good_snapshot_is_proven_and_its_source_is_only_read(dirty_source):  # noqa: F811
    before, refs = handoff.status_entries(dirty_source), git(dirty_source, "for-each-ref")
    archive, m = handoff.capture(dirty_source, prove=True)
    assert m["proof"] == {"ok": True, "why": ""}
    assert handoff.status_entries(dirty_source) == before and git(dirty_source, "for-each-ref") == refs
    assert "proof" not in handoff.read_manifest(archive) and "proof" not in handoff.capture(dirty_source)[1]


def test_the_clones_and_their_other_branches_are_proven_too(session, origin, tmp_path):  # noqa: F811
    wt, log = session
    c = beside(origin, tmp_path, log, wt)
    git(c, "checkout", "-q", "-b", "side")
    (c / "side.py").write_text("side\n")
    git(c, "add", ".")
    git(c, "commit", "-q", "-m", "on another branch")
    git(c, "checkout", "-q", "main")
    (c / "app.py").write_text("not committed\n")
    archive, m = handoff.capture(wt, session_log=log, prove=True)
    assert m["proof"]["ok"], m["proof"]
    [row] = m["clones"]
    broken = edited(archive, **{row["member"]: edited(handoff._members(archive)[row["member"]], drop=["branches.bundle"],
                                                      **{"unstaged.patch": b"not a patch\n"})})
    proof = handoff.proof_of(wt, broken)
    assert not proof["ok"] and "the clone" in proof["why"] and "unstaged.patch did not apply" in proof["why"]


def test_a_commit_that_is_neither_on_the_remote_nor_packed_is_found_now(dirty_source):  # noqa: F811
    """The machine still has it, so unpacking there with all it holds would hide exactly this."""
    archive, _ = handoff.capture(dirty_source)
    proof = handoff.proof_of(dirty_source, edited(archive, drop=["local.bundle"]))
    assert not proof["ok"] and "neither on the remote nor in the snapshot" in proof["why"]


def test_files_that_come_back_different_are_not_proven(dirty_source):  # noqa: F811
    archive, _ = handoff.capture(dirty_source)
    some = next(n for n in handoff._members(archive) if n.startswith("untracked/"))
    proof = handoff.proof_of(dirty_source, edited(archive, drop=[some]))
    assert not proof["ok"] and "git status" in proof["why"]


def test_a_clean_checkout_off_a_shallow_clone_is_proven(origin, tmp_path):  # noqa: F811
    for n in range(3):
        (tmp_path / "seed" / "app.py").write_text(f"v{n}\n")
        git(tmp_path / "seed", "commit", "-q", "-am", f"v{n}")
    git(tmp_path / "seed", "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{origin}", "shallow")
    (tmp_path / "shallow" / "new.py").write_text("x\n")
    assert handoff.capture(tmp_path / "shallow", prove=True)[1]["proof"]["ok"]


def test_a_plain_folder_is_proven_by_its_checksums(plain_folder):  # noqa: F811
    archive, m = handoff.capture(plain_folder, prove=True)
    assert m["proof"]["ok"], m["proof"]
    some = next(n for n in handoff._members(archive) if n.startswith("files/"))
    assert not handoff.proof_of(plain_folder, edited(archive, **{some: b"other"}))["ok"]


@pytest.mark.parametrize("how", ["garbage", "slow"])
def test_what_cannot_be_tried_is_not_proven_and_the_pack_still_goes(dirty_source, tmp_path, monkeypatch, how):  # noqa: F811
    if how == "slow":
        monkeypatch.setattr(handoff, "PROVE_SECONDS", -1)
        proof = handoff.capture(dirty_source, prove=True)[1]["proof"]
    else:
        proof = handoff.proof_of(dirty_source, b"not a tar")
    assert not proof["ok"] and proof["why"]
    assert how != "slow" or "too long" in proof["why"]
    handoff.pack_into(str(tmp_path), str(dirty_source), "", False, "", True)
    assert "proof" in json.loads((tmp_path / "pack.json").read_text())["manifest"]


def test_the_same_work_is_the_same_in_a_clone_that_shortens_file_ids_otherwise(origin, dirty_source, tmp_path):  # noqa: F811
    """What git does by itself as a clone's history grows: a big repo's work read as changed in a shallow clone."""
    git(dirty_source, "config", "core.abbrev", "12")
    archive, m = handoff.capture(dirty_source, prove=True)
    assert m["proof"]["ok"], m["proof"]
    assert handoff.restore(clone(origin, tmp_path / "there"), archive)["ok"]
    older = {k: v for k, v in m.items() if k != "diff_full_sha256"}
    assert not handoff._same_diff(clone(origin, tmp_path / "other"), older)
