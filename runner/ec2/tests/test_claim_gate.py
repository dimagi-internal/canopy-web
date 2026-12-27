"""The box says on its heartbeat why it is not claiming.

A box that skips its own claim looks online, ready and idle to the server, and
only journald would say which of its limits said no. `claim_gate` is the one gate
both claim loops ask, and the `claim` health check reports it.
"""
from __future__ import annotations

import pytest

_MEMINFO = "MemTotal:        8388608 kB\nMemAvailable:    {avail} kB\n"


@pytest.fixture
def box(cloud_runner, monkeypatch):
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT.clear()
    monkeypatch.setattr(cloud_runner, "MAX_CONCURRENT_TURNS", 4)
    monkeypatch.setattr(cloud_runner, "_read_meminfo", lambda: _MEMINFO.format(avail=3 * 1024 * 1024))
    monkeypatch.setattr(cloud_runner, "_NOT_CLAIMING_SINCE", None)
    monkeypatch.setattr(cloud_runner, "_disk_free_bytes", lambda: 50 * 1024 ** 3)
    # The gate reaps stray npm first (test_stray_npm.py); never on the test box's /proc.
    monkeypatch.setattr(cloud_runner, "_reap_stray_npm_if_due", lambda **kw: None)
    return cloud_runner


def _in_flight(cr, *ids):
    with cr._TURNS_LOCK:
        for t in ids:
            cr._IN_FLIGHT[t] = None


def test_claiming_names_the_load_and_free_memory(box):
    _in_flight(box, "a" * 36)
    assert box.claim_gate() == (True, "", "claiming · 1/4 turns in flight · 3.0 GiB free")


def test_at_the_turn_cap_it_names_the_turns_and_how_long(box):
    _in_flight(box, "c1371487-aaaa", "0547f2f2-bbbb", "11111111-cccc", "22222222-dddd")
    assert box.claim_gate(now=1000.0)[:2] == (False, "turn_cap")
    claiming, reason, detail = box.claim_gate(now=1000.0 + 14 * 60)
    assert detail == ("not claiming for 14m: at turn cap 4/4 "
                      "(in flight: 0547f2f2, 11111111, 22222222, c1371487)")


def test_short_memory_names_free_against_the_floor(box, monkeypatch):
    monkeypatch.setattr(box, "_read_meminfo", lambda: _MEMINFO.format(avail=629_146))
    claiming, reason, detail = box.claim_gate(now=50.0)
    assert (claiming, reason) == (False, "memory")
    assert detail == "not claiming for <1m: 0.6 GiB free < the 2.0 GiB a new turn needs (0/4 turns in flight)"


def test_memory_not_a_count_says_how_many_turns_run(box, monkeypatch):
    """A 16 GB box refused an eleventh turn with 7 GB free."""
    big = "MemTotal:       16077824 kB\nMemAvailable:    {avail} kB\n"
    cap = box._default_max_concurrent(big)
    monkeypatch.setattr(box, "MAX_CONCURRENT_TURNS", cap)
    _in_flight(box, *(f"t{i}" for i in range(14)))
    monkeypatch.setattr(box, "_read_meminfo", lambda: big.format(avail=7 * 1024 * 1024))
    assert box.claim_gate()[0] is True
    # The same turns, now holding more: the box takes no other.
    monkeypatch.setattr(box, "_read_meminfo", lambda: big.format(avail=1536 * 1024))
    assert box.claim_gate()[:2] == (False, "memory")


def test_a_burst_is_not_judged_on_memory_its_first_turns_will_take(box, monkeypatch):
    monkeypatch.setattr(box, "MAX_CONCURRENT_TURNS", 30)
    monkeypatch.setattr(box, "_TURN_MEMORY", {})
    monkeypatch.setattr(box, "_run_turn", lambda *a, **k: None)
    monkeypatch.setattr(box, "adoptable_turn", lambda turn: False)
    monkeypatch.setattr(box, "_api", lambda *a, **k: (200, None))
    # 3 GiB free: one turn and the floor fit; a second would need what the first will hold.
    started = 0
    while box.claim_gate()[0]:
        assert box._start_turn("r1", {"id": f"turn-{started}"})
        started += 1
    assert started == 2
    assert "2.0 of it for turns just started" in box.claim_gate()[2]
    # What a turn already holds is in the free figure, so it is not counted twice.
    box._TURN_MEMORY.update({f"turn-{i}": {"now_kb": box.NEW_TURN_KB} for i in range(2)})
    assert box.claim_gate()[0] is True
    # Nor is a turn's share kept for ever when nothing measures it.
    box._TURN_MEMORY.clear()
    for t in box._STARTED_AT:
        box._STARTED_AT[t] -= box.NEW_TURN_SECONDS
    assert box.claim_gate()[0] is True


_GIB = 1024 * 1024


def _held(box, turn, *gib, minute=0):
    """The running `turn` held each of `gib` in turn, a minute apart, the last one now."""
    rec = box._TURN_MEMORY.setdefault(turn, {})
    now = int(box.time.monotonic() // 60) - minute
    rec["now_kb"] = int(gib[-1] * _GIB)
    rec["recent"] = [(now - i, int(g * _GIB)) for i, g in enumerate(reversed(gib))][::-1]


@pytest.fixture
def big_box(box, monkeypatch):
    """A fleet machine: 16 GB, its turns measured."""
    monkeypatch.setattr(box, "MAX_CONCURRENT_TURNS", 30)
    monkeypatch.setattr(box, "_TURN_MEMORY", {})
    monkeypatch.setattr(box, "_memory_stalled", lambda: None)
    box.free = lambda gib: monkeypatch.setattr(box, "_read_meminfo", lambda: (
        f"MemTotal:       16077824 kB\nMemAvailable:    {int(gib * _GIB)} kB\n"))
    return box


def test_a_running_turns_next_test_run_is_left_room(big_box):
    """Machines ran out of memory over half an hour after their last new turn: the turns running
    there went between 0.4 and 2.5 GiB again and again, and were judged on the low moments."""
    ids = [f"t{i}" for i in range(11)]
    _in_flight(big_box, *ids)
    for t in ids[1:]:
        _held(big_box, t, 0.6, 0.6)
    _held(big_box, ids[0], 0.6, 3.1, 0.6)
    big_box.free(4.0)
    claiming, reason, detail = big_box.claim_gate(now=1.0)
    assert (claiming, reason) == (False, "memory")
    assert "4.0 GiB free, 2.5 of it for a running turn that held that much more lately, < the 2.0 GiB" in detail
    # While it holds that memory, the free figure says so already: it is not counted twice.
    _held(big_box, ids[0], 0.6, 3.1)
    assert big_box.claim_gate()[0] is True


def test_what_a_turn_may_take_again_does_not_close_a_machine_with_room(big_box):
    ids = [f"t{i}" for i in range(10)]
    _in_flight(big_box, *ids)
    # Ten turns, over 7 GB free, each of them after a heavy test run: one more fits.
    for t in ids:
        _held(big_box, t, 0.6, 4.0, 0.6)
    big_box.free(7.0)
    assert big_box.claim_gate()[0] is True
    # A turn that once held 12 GiB is not expected to take more than a quarter of the machine.
    _held(big_box, ids[0], 12.0, 0.6)
    assert big_box.claim_gate()[0] is True


def test_a_peak_long_past_and_a_turn_nobody_measured_hold_nothing_back(big_box):
    _in_flight(big_box, "t0", "t1")
    big_box._TURN_MEMORY["t1"] = {"pid": 7}
    _held(big_box, "t0", 5.0, minute=big_box.GROW_BACK_MINUTES)
    big_box._TURN_MEMORY["t0"]["now_kb"] = 0
    big_box.free(2.1)
    assert big_box.claim_gate()[0] is True


def test_no_new_turn_while_work_waits_on_memory(box, monkeypatch, tmp_path):
    (tmp_path / "pressure").mkdir()
    reading = tmp_path / "pressure" / "memory"
    monkeypatch.setattr(box, "PROC_ROOT", tmp_path)
    monkeypatch.setattr(box, "CLAIM_MAX_MEMORY_WAIT_PCT", 10.0)
    line = "some avg10={} avg60=0.50 avg300=0.10 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"
    reading.write_text(line.format("17.72"))
    claiming, reason, detail = box.claim_gate(now=5.0)
    assert (claiming, reason) == (False, "memory")
    assert "waited on memory 18% of the last 10s" in detail
    reading.write_text(line.format("3.10"))
    assert box.claim_gate()[0] is True
    reading.unlink()  # a kernel that does not say never blocks
    assert box.claim_gate()[0] is True


def test_a_refused_token_and_an_unknown_data_mode_are_named(box, monkeypatch):
    monkeypatch.setattr(box, "_TOKEN_REFUSED_AT", 1.0)
    assert box.claim_gate()[:2] == (False, "token_refused")
    monkeypatch.setattr(box, "_TOKEN_REFUSED_AT", 0.0)
    monkeypatch.setattr(box, "RUNNER_DATA_MODE", "bogus")
    claiming, reason, detail = box.claim_gate()
    assert (claiming, reason) == (False, "data_mode")
    assert "'bogus'" in detail


def test_the_streak_restarts_once_it_claims_again(box):
    _in_flight(box, "x1", "x2", "x3", "x4")
    box.claim_gate(now=0.0)
    assert "2h05m" in box.claim_gate(now=125 * 60)[2]
    with box._TURNS_LOCK:
        box._IN_FLIGHT.pop("x1")
    assert box.claim_gate(now=126 * 60)[0] is True
    _in_flight(box, "x1")
    assert "<1m" in box.claim_gate(now=127 * 60)[2]


def test_the_heartbeat_carries_the_claim_check(box):
    _in_flight(box, "x1", "x2", "x3", "x4")
    checks = {c["name"]: c for c in box.health_report()["checks"]}
    assert checks["claim"]["status"] == "warn"
    assert "at turn cap 4/4" in checks["claim"]["detail"]
    with box._TURNS_LOCK:
        box._IN_FLIGHT.clear()
    checks = {c["name"]: c for c in box.health_report()["checks"]}
    assert checks["claim"] == {"name": "claim", "status": "ok",
                               "detail": "claiming · 0/4 turns in flight · 3.0 GiB free"}


def test_both_claim_loops_ask_the_one_gate(box, monkeypatch):
    monkeypatch.setattr(box, "claim_gate", lambda **k: (False, "turn_cap", "x"))
    sent = []
    monkeypatch.setattr(box, "_ws_request", lambda *a, **k: sent.append(a) or {})
    assert box._claim_and_run_once(object(), "r1") is False
    assert sent == []
    import inspect
    src = inspect.getsource(box)
    assert src.count("claiming, reason, _ = claim_gate()") == 2


def test_a_full_disk_stops_claims_and_names_free_against_the_floor(box, monkeypatch):
    """A turn started on a full root volume dies when its CLI cannot write; it waits
    for a box with room instead."""
    monkeypatch.setattr(box, "_disk_free_bytes", lambda: 0)
    _in_flight(box, "x1")
    claiming, reason, detail = box.claim_gate(now=10.0)
    assert (claiming, reason) == (False, "disk")
    assert detail == ("not claiming for <1m: / has 0.0 GiB free < 2.0 GiB floor "
                      "(1/4 turns in flight); see the `disk` check")
    checks = {c["name"]: c for c in box.health_report()["checks"]}
    assert checks["claim"]["status"] == "warn"


def test_unreadable_disk_never_blocks_a_claim(box, monkeypatch):
    monkeypatch.setattr(box, "_disk_free_bytes", lambda: None)
    assert box.claim_gate()[0] is True
