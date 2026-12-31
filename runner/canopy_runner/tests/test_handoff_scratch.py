"""A move carries the loose files of the session's scratch folder, names what stays, and can say
beforehand whether the session could be packed whole (handoff.py `scratch_files`, `check`).

Real git and real files, as in test_handoff_clones.py."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from canopy_runner import clones, handoff
from tests.test_handoff import clone, git, origin, target_worktree  # noqa: F401 — `origin` is a fixture

SID = "8ed3e73c-c41e-4115-80d9-81b0866e8851"


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(clones.tempfile, "gettempdir", lambda: str(root))
    # The CLI's name repeats the whole path: under pytest's own, too long for Windows.
    monkeypatch.setattr(clones, "scratch_name", lambda folder: Path("claude", Path(folder).name))
    return root


@pytest.fixture
def session(origin, tmp_path, tmp_root):  # noqa: F811
    """A session's clean worktree and its scratch folder."""
    wt = target_worktree(origin, tmp_path, "sess")
    return wt, scratch_of(tmp_root, wt)


def scratch_of(tmp_root, wt, sid=SID):
    pad = tmp_root / clones.scratch_name(wt) / sid / "scratchpad"
    pad.mkdir(parents=True)
    return pad


def move(wt, origin, tmp_path, name="target", **kw):  # noqa: F811
    archive, m = handoff.capture(wt, **kw)
    target = target_worktree(origin, tmp_path, name)
    return m, target, handoff.restore(target, archive, clone_url=lambda repo: str(origin))


def test_scratch_files_travel_and_what_stays_is_named(session, origin, tmp_path, monkeypatch):  # noqa: F811
    wt, pad = session
    (pad / "data").mkdir()
    (pad / "data" / "rows.json").write_text("[1]")
    (pad / "run.sh").write_text("true\n")
    (pad / "run.sh").chmod(0o755)
    (pad / ".env").write_text("K=v")
    (pad / "node_modules").mkdir()
    (pad / "node_modules" / "x.js").write_text("x")
    (pad / "link").symlink_to("/etc/passwd")
    monkeypatch.setattr(handoff, "MAX_FILE_BYTES", 1000)
    (pad / "big.bin").write_bytes(os.urandom(1001))

    m, target, report = move(wt, origin, tmp_path)
    assert set(m["scratch"]["files"]) == {f"{SID}/data/rows.json", f"{SID}/run.sh"}
    why = {x["path"]: x["why"] for x in m["scratch"]["left"]}
    assert set(why) == {f"{SID}/.env", f"{SID}/node_modules/", f"{SID}/big.bin"} and m["scratch"]["left_count"] == 3
    back = target / handoff.SCRATCH_DIR / SID
    assert (back / "data" / "rows.json").read_text() == "[1]" and os.access(back / "run.sh", os.X_OK)
    # Working files: one that stayed is said, and the work itself still counts as restored.
    assert report["ok"] is True and report["scratch"]["files"] == 2 and report["scratch"]["left_count"] == 3
    assert handoff.status_entries(target) == []
    assert "2 scratch file(s), 3 left behind" in handoff.summary(report)


def test_the_next_move_takes_them_on_and_the_newer_of_two_wins(session, origin, tmp_path, tmp_root):  # noqa: F811
    wt, pad = session
    for name in ("kept", "changed"):
        (pad / name).write_text("first")
        os.utime(pad / name, (1_700_000_000, 1_700_000_000))
    _, there, _ = move(wt, origin, tmp_path)
    (scratch_of(tmp_root, there) / "changed").write_text("second")
    _, last, report = move(there, origin, tmp_path, "target2")
    back = last / handoff.SCRATCH_DIR / SID
    assert report["ok"] and [(back / n).read_text() for n in ("kept", "changed")] == ["first", "second"]


def _old_and_current(wt, tmp_root, old: bytes, new: bytes):
    """What an earlier move brought, and what the session works on now."""
    before = wt / handoff.SCRATCH_DIR / "0-earlier"
    before.mkdir(parents=True)
    handoff._exclude(wt, handoff.SCRATCH_DIR)
    for n in range(3):
        (before / f"old{n}.bin").write_bytes(old)
        os.utime(before / f"old{n}.bin", (1_700_000_000, 1_700_000_000))
    (tmp_root / clones.scratch_name(wt) / SID / "scratchpad" / "now.bin").write_bytes(new)


def test_the_current_files_are_taken_before_what_an_earlier_move_brought(session, tmp_root, monkeypatch):
    wt, _ = session
    _old_and_current(wt, tmp_root, b"old", b"now")
    monkeypatch.setattr(handoff, "MAX_SCRATCH_FILES", 2)
    found, left = handoff.scratch_files(wt)
    assert set(found) == {f"{SID}/now.bin", "0-earlier/old0.bin"}
    assert {x["path"] for x in left} == {"0-earlier/old1.bin", "0-earlier/old2.bin"}


def test_under_the_cap_a_current_file_goes_before_smaller_old_ones(session, tmp_root):
    wt, _ = session
    _old_and_current(wt, tmp_root, os.urandom(60_000), os.urandom(100_000))
    _, m = handoff.capture(wt, max_bytes=240_000)
    assert f"{SID}/now.bin" in m["scratch"]["files"] and m["scratch"]["left_count"] >= 1


def _aged(path: Path, age: int, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (1_800_000_000 - age, 1_800_000_000 - age))


def test_past_the_count_the_newest_current_files_are_taken(session, monkeypatch):
    wt, pad = session
    for n, name in enumerate(("z-now", "m/before", "a-old", "b-older")):
        _aged(pad / name, n * 100)
    monkeypatch.setattr(handoff, "MAX_SCRATCH_FILES", 2)
    found, left = handoff.scratch_files(wt)
    assert list(found) == [f"{SID}/z-now", f"{SID}/m/before"]
    assert [x["path"] for x in left] == [f"{SID}/a-old", f"{SID}/b-older"]


def test_past_the_size_of_a_move_the_newest_current_files_are_packed(session):
    wt, pad = session
    _aged(pad / "a-old", 900, os.urandom(80_000))
    _aged(pad / "z-now", 0, os.urandom(100_000))
    _, m = handoff.capture(wt, max_bytes=205_000)
    assert list(m["scratch"]["files"]) == [f"{SID}/z-now"]
    assert [x["path"] for x in m["scratch"]["left"]] == [f"{SID}/a-old"]


def test_a_file_an_earlier_move_brought_and_the_session_changed_since_leads_the_old_ones(session, tmp_root, monkeypatch):
    wt, _ = session
    _old_and_current(wt, tmp_root, b"old", b"now")
    (wt / handoff.SCRATCH_DIR / "0-earlier" / "old2.bin").write_bytes(b"changed here")
    monkeypatch.setattr(handoff, "MAX_SCRATCH_FILES", 2)
    assert list(handoff.scratch_files(wt)[0]) == [f"{SID}/now.bin", "0-earlier/old2.bin"]


def test_old_files_from_a_machine_whose_clock_was_ahead_never_go_before_current_ones(session, tmp_root, monkeypatch):
    wt, _ = session
    _old_and_current(wt, tmp_root, b"old", b"now")
    for p in (wt / handoff.SCRATCH_DIR / "0-earlier").iterdir():
        os.utime(p, (4_000_000_000, 4_000_000_000))
    monkeypatch.setattr(handoff, "MAX_SCRATCH_FILES", 1)
    assert list(handoff.scratch_files(wt)[0]) == [f"{SID}/now.bin"]


def test_a_current_file_an_earlier_move_also_brought_stays_a_current_one(session, tmp_root, monkeypatch):
    wt, pad = session
    _old_and_current(wt, tmp_root, b"old", b"now")
    _aged(pad / "both", 500)
    _aged(wt / handoff.SCRATCH_DIR / SID / "both", 100, b"written last")
    monkeypatch.setattr(handoff, "MAX_SCRATCH_FILES", 2)
    found, _ = handoff.scratch_files(wt)
    assert set(found) == {f"{SID}/now.bin", f"{SID}/both"} and found[f"{SID}/both"].read_bytes() == b"written last"


@pytest.mark.parametrize("notes, size", [(300, 20 * 1024), (300, 64 * 1024), (1900, 10 * 1024)])
def test_a_few_large_new_files_never_push_out_the_notes(session, notes, size):
    wt, pad = session
    for n in range(notes):
        _aged(pad / f"note{n}.md", 1000 + n, os.urandom(size))
    for n in range(6):
        _aged(pad / f"new{n}.log", n, os.urandom(7 * 1024 * 1024))
    _, m = handoff.capture(wt)
    assert {f"{SID}/note{n}.md" for n in range(notes)} <= set(m["scratch"]["files"])
    assert notes * size > 7 * 1024 * 1024 or f"{SID}/new0.log" in m["scratch"]["files"]


def test_notes_leave_room_for_the_newest_large_files(session, monkeypatch):
    wt, pad = session
    small = handoff.SMALL_SCRATCH_BYTES
    for n in range(20):
        _aged(pad / f"note{n:02}.md", 1000 + n, b"x" * small)
    _aged(pad / "new.bin", 0, b"x" * (small + 1))
    with monkeypatch.context() as m:
        m.setattr(handoff, "MAX_SCRATCH_FILES", 10)
        assert list(handoff.scratch_files(wt)[0]) == [*(f"{SID}/note{n:02}.md" for n in range(9)), f"{SID}/new.bin"]
    monkeypatch.setattr(handoff, "MAX_SCRATCH_BYTES", 10 * small)
    assert list(handoff.scratch_files(wt)[0]) == [
        *(f"{SID}/note{n:02}.md" for n in range(5)), f"{SID}/new.bin", *(f"{SID}/note{n:02}.md" for n in range(5, 8))]


def test_the_sessions_own_files_in_a_virtual_environment_or_a_package_travel(session):
    """An agent works inside one, or patches a package it unpacked: only the folders skipped by name stay."""
    wt, pad = session
    mine = ("work/pyvenv.cfg", "work/analysis.py", "work/lib/helpers.py", "work/lib/python3.13/mine.py",
            "work/lib/python3.13/site-packages/pkg/mod.py", "wheel/pkg-1.0.dist-info/RECORD",
            "wheel/tests/test_mine.py", "npm/package/index.js")
    for name in (*mine, ".venv/lib/x.py"):
        _aged(pad / name, 0)
    found, left = handoff.scratch_files(wt)
    assert set(found) == {f"{SID}/{n}" for n in mine}
    assert [x["path"] for x in left] == [f"{SID}/.venv/"]


def test_a_clone_with_no_commit_yet_travels_as_loose_files(session, origin, tmp_path):  # noqa: F811
    wt, pad = session
    git(tmp_path, "init", "-q", str(pad / "base"))
    (pad / "base" / "draft.py").write_text("x = 1\n")
    pushed = clone(origin, pad / "repo")
    m, target, report = move(wt, origin, tmp_path)
    assert report["ok"] is True and m["clones_left"] == []
    assert list(m["scratch"]["files"]) == [f"{SID}/base/draft.py"], f"not the files of {pushed}"
    assert (target / handoff.SCRATCH_DIR / SID / "base" / "draft.py").read_text() == "x = 1\n"


def test_scratch_files_give_way_to_the_work_and_the_conversation(session, origin, tmp_path):  # noqa: F811
    wt, pad = session
    (wt / "work.bin").write_bytes(os.urandom(200_000))
    log = tmp_path / "log.jsonl"
    log.write_text('{"a": 1}\n')
    (pad / "small.bin").write_bytes(os.urandom(10_000))
    (pad / "large.bin").write_bytes(os.urandom(300_000))
    cap = 400_000
    m, target, report = move(wt, origin, tmp_path, transcript=log, max_bytes=cap)
    assert m["bytes"] <= cap and m["transcript"] and report["ok"] is True
    assert list(m["scratch"]["files"]) == [f"{SID}/small.bin"]
    assert [x["path"] for x in m["scratch"]["left"]] == [f"{SID}/large.bin"]
    assert (target / "work.bin").stat().st_size == 200_000
    m, _, report = move(wt, origin, tmp_path, "target2", max_bytes=210_000)
    assert m["bytes"] <= 210_000 and m["scratch"]["files"] == {} and m["scratch"]["left_count"] == 2 and report["ok"]


def test_a_scratch_file_an_older_one_is_in_the_way_of_goes_beside_it(session, origin, tmp_path):  # noqa: F811
    wt, pad = session
    (pad / "a").write_text("one")
    archive, _ = handoff.capture(wt)
    target = target_worktree(origin, tmp_path)
    (target / handoff.SCRATCH_DIR / SID).mkdir(parents=True)
    (target / handoff.SCRATCH_DIR / SID / "a").write_text("somebody's")
    for _ in range(2):   # and a second restore of the same snapshot makes no third copy
        report = handoff.restore(target, archive)
        assert report["ok"] is True and report["scratch"]["beside"] == [f"{SID}/a-2"]
        kept = {p.name: p.read_text() for p in (target / handoff.SCRATCH_DIR / SID).iterdir()}
        assert kept == {"a": "somebody's", "a-2": "one"}


def test_a_plain_folders_scratch_travels_once(tmp_path, tmp_root):
    folder = tmp_path / "plain"
    folder.mkdir()
    assert handoff.nothing_to_lose(folder, None)
    (scratch_of(tmp_root, folder) / "notes.md").write_text("n")
    assert not handoff.nothing_to_lose(folder, None)
    archive, _ = handoff.capture(folder)
    there = tmp_path / "there"
    assert handoff.restore(there, archive)["ok"] is True
    _, m = handoff.capture(there)
    assert m["files"] == {} and list(m["scratch"]["files"]) == [f"{SID}/notes.md"]


def test_check_says_whether_a_session_could_be_packed_whole(session, origin, tmp_path, monkeypatch):  # noqa: F811
    wt, pad = session
    (pad / "huge").write_text("a scratch file never holds a move")
    assert handoff.check(wt, None) == ""
    c = clone(origin, pad / "repo")
    (c / "app.py").write_text("changed\n")
    git(c, "stash")
    assert "1 git clone(s)" in handoff.check(wt, None) and str(pad) not in handoff.check(wt, None)
    git(c, "stash", "drop")
    (wt / "new.bin").write_bytes(os.urandom(50_000))
    monkeypatch.setattr(handoff.capture, "__kwdefaults__", {**handoff.capture.__kwdefaults__, "max_bytes": 20_000})
    assert "over the" in handoff.check(wt, None)


def test_check_tries_again_when_a_file_changed_under_it(session, monkeypatch):
    wt, _ = session
    calls = []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) < 3:
            raise FileNotFoundError("gone")
        return b"", {}

    monkeypatch.setattr(handoff, "capture", flaky)
    assert handoff.check(wt, None) == "" and len(calls) == 3


# -- held folders: what an agent put aside to be kept (`~/.<agent>/held/<name>`) ----------------

@pytest.fixture
def home(tmp_path, monkeypatch):
    at = tmp_path / "home"
    at.mkdir()
    monkeypatch.setattr(clones.Path, "home", classmethod(lambda cls: at))
    return at


def _hold(home, name, data=b"a bundle", agent="ada"):
    item = home / f".{agent}" / "held" / name
    item.mkdir(parents=True)
    (item / "work.bundle").write_bytes(data)
    return item


def _log(tmp_path, *commands, began="2020-01-01T00:00:00Z"):
    log = tmp_path / "sid.jsonl"
    rows = [{"timestamp": began}, *({"message": {"content": [{"type": "tool_use", "input": {"command": c}}]}}
                                    for c in commands)]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return log


def test_what_the_session_held_travels_and_the_rest_is_only_named(session, origin, tmp_path, home):  # noqa: F811
    wt, _ = session
    _hold(home, "ticket-1")
    _hold(home, "ticket-10")
    _hold(home, "ticket-1", b"another agent's", agent="hal")
    log = _log(tmp_path, "cd ~/.ada/held && cp /x/work.bundle ticket-1/")
    m, target, report = move(wt, origin, tmp_path, session_log=log)
    assert report["ok"], report
    assert m["held"] == ["ada/ticket-1"] and m["held_others"] == ["ada/ticket-10", "hal/ticket-1"]
    assert handoff.own_work(m) and not m.get("clones_left")
    assert (target / handoff.SCRATCH_DIR / "held/ada/ticket-1/work.bundle").read_bytes() == b"a bundle"
    assert not (target / handoff.SCRATCH_DIR / "held/hal").exists()


def test_held_work_that_was_only_read_is_not_the_sessions(session, tmp_path, home):
    wt, _ = session
    _hold(home, "ticket-1")
    m = handoff.capture(wt, session_log=_log(tmp_path, "ls ~/.ada/held/ticket-1", began="2999-01-01T00:00:00Z"))[1]
    assert m["held"] == [] and m["held_others"] == ["ada/ticket-1"] and not handoff.own_work(m)


@pytest.mark.parametrize("what", ["secret", "no room", "unreadable list"])
def test_held_work_that_cannot_travel_is_work_left_behind(session, tmp_path, home, monkeypatch, what):
    wt, _ = session
    item = _hold(home, "ticket-1", os.urandom(200_000) if what == "no room" else b"x")
    if what == "secret":
        (item / ".env").write_text("K=v")
    if what == "unreadable list":
        monkeypatch.setattr(clones, "held", lambda log: (_ for _ in ()).throw(OSError("disk")))
    kw = {"max_bytes": 100_000} if what == "no room" else {}
    m = handoff.capture(wt, session_log=_log(tmp_path, "tar x -C ~/.ada/held/ticket-1"), **kw)[1]
    assert m["clones_left"] and handoff.own_work(m)
