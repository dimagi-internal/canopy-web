"""Once a minute the box writes down how its machine is doing and sends it, whether or not a
turn runs; what canopy-web did not take is sent with the next one."""
from __future__ import annotations

import collections
import os

import pytest

TURN = "11111111-2222-3333-4444-555555555555"
MB = 1024


def _proc(root, pid, parent, name, mb, uid):
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "status").write_text(f"Name:\t{name}\nPPid:\t{parent}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
                              f"RssAnon:\t{mb * MB} kB\n")


@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    proc = tmp_path / "proc"
    (proc / "pressure").mkdir(parents=True)
    monkeypatch.setattr(cloud_runner, "PROC_ROOT", proc)
    monkeypatch.setattr(cloud_runner, "_TURN_MEMORY", {})
    monkeypatch.setattr(cloud_runner, "_OUTSIDE_TURNS", [])
    monkeypatch.setattr(cloud_runner, "_MACHINE_SAMPLES", collections.deque(maxlen=3))
    monkeypatch.setattr(cloud_runner, "_memory_loop", lambda: None)
    monkeypatch.setattr(cloud_runner, "_in_flight_ids", lambda: [TURN])
    monkeypatch.setattr(cloud_runner, "claim_gate", lambda: (False, "memory", "0.5 GiB free"))
    cloud_runner.free = 6000
    monkeypatch.setattr(cloud_runner, "_read_meminfo", lambda: (
        f"MemTotal: {15000 * MB} kB\nMemAvailable: {cloud_runner.free * MB} kB\n"
        f"SwapTotal: {100 * MB} kB\nSwapFree: {60 * MB} kB\n"))
    cloud_runner.proc = proc
    return cloud_runner


def _stat(box, busy, idle, ooms):
    (box.proc / "stat").write_text(f"cpu  {busy} 0 0 {idle} 0 0 0 0 9 9\n")
    (box.proc / "vmstat").write_text(f"nr_free 1\noom_kill {ooms}\n")


def test_a_sample_says_what_changed_in_its_minute(box):
    _stat(box, 100, 900, 4)
    (box.proc / "pressure" / "memory").write_text(
        "some avg10=1.00 avg60=12.50 avg300=3.00 total=9\nfull avg10=0 avg60=1.00 avg300=0 total=1\n")
    sampler = box._MachineSampler()
    me = os.getuid()
    _proc(box.proc, 10, 1, "claude", 900, me + 1)      # a turn run as its agent's own user
    _proc(box.proc, 20, 1, "python3", 300, me)         # nobody's turn: the daemon, a leftover
    _proc(box.proc, 30, 1, "postgres", 5000, me + 2)   # another user's: never named
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    box.free = 200
    sampler.look()                                     # a dip between two samples
    box.free = 5000
    _stat(box, 400, 1000, 6)
    got = sampler.sample()

    assert got["cpu_pct"] == 75.0 and got["oom_kills"] == 2
    assert (got["mem_total_mb"], got["mem_available_mb"], got["mem_available_min_mb"]) == (15000, 5000, 200)
    assert got["swap_used_mb"] == 40 and got["memory_wait_pct"] == 12.5
    assert "cpu_wait_pct" not in got, "what could not be read is left out, never 0"
    assert got["turns"] == 1 and got["turns_mb"] == 900 and got["not_claiming"] == "memory"
    assert got["turn_memory"] == [{"turn": TURN, "mb": 900}]
    assert got["outside_turns"] == [{"name": "python3", "mb": 300}]
    again = sampler.sample()
    assert again["oom_kills"] == 0 and again["mem_available_min_mb"] == 5000


@pytest.mark.parametrize("status,left", [(200, 0), (404, 0), (422, 0), (0, 2), (503, 2), (401, 2)])
def test_what_canopy_web_did_not_take_is_sent_again(box, monkeypatch, status, left):
    sent = []
    monkeypatch.setattr(box, "_api", lambda m, path, body, **k: (sent.append((path, body)), (status, None))[1])
    box._send_machine_samples("r1")
    assert not sent, "nothing to say, nothing sent"
    box._MACHINE_SAMPLES.extend([{"at": 1}, {"at": 2}])
    box._send_machine_samples("r1")
    assert sent == [("/runners/r1/machine-samples", {"samples": [{"at": 1}, {"at": 2}]})]
    assert len(box._MACHINE_SAMPLES) == left


def test_every_clock_minute_gets_one_sample_however_long_a_look_takes(box, monkeypatch):
    clock = {"now": 6_000_057.0}
    taken = []

    class Sampler:
        def look(self):
            clock["now"] += 0.7   # reading a busy box is not free

        def sample(self):
            taken.append(int(clock["now"] // 60))
            return {"at": clock["now"]}

    def sleep(seconds):
        clock["now"] += seconds
        box._stop = clock["now"] > 6_000_057 + 3 * 3600

    monkeypatch.setattr(box, "_stop", False)
    monkeypatch.setattr(box, "_MachineSampler", Sampler)
    monkeypatch.setattr(box, "_send_machine_samples", lambda runner_id: None)
    monkeypatch.setattr(box.time, "time", lambda: clock["now"])
    monkeypatch.setattr(box.time, "sleep", sleep)
    box._watch_machine("r1")
    assert len(taken) >= 179 and taken == list(range(taken[0], taken[0] + len(taken)))


def test_a_node_program_is_called_node(box):
    _proc(box.proc, 40, 1, "MainThread", 100, os.getuid())
    assert box._process_memory()[40][1] == "node"
