"""What a turn's processes used on the box goes with its finish (`memory_use`).

The per-turn budget behind MAX_CONCURRENT_TURNS was a guess nobody could check. The sampler
reads the same facts for a turn run as this user and one run as its agent's own user.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

TURN = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-8888-7777-6666-555555555555"
MB = 1024


def _proc(root, pid, parent, name, mb, *, swap=0, cgroup="0::/system.slice/canopy-runner@x.service"):
    d = root / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "status").write_text(
        f"Name:\t{name}\nPPid:\t{parent}\nVmRSS:\t{(mb + 500) * MB} kB\nRssAnon:\t{mb * MB} kB\n"
        f"RssFile:\t{500 * MB} kB\nRssShmem:\t0 kB\nVmSwap:\t{swap * MB} kB\n")
    (d / "cgroup").write_text(cgroup + "\n")


@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner, "PROC_ROOT", tmp_path / "proc")
    monkeypatch.setattr(cloud_runner, "CGROUP_ROOT", tmp_path / "cgroup")
    monkeypatch.setattr(cloud_runner, "TURN_STATE_ROOT", tmp_path / "turns")
    monkeypatch.setattr(cloud_runner, "_TURN_MEMORY", {})
    monkeypatch.setattr(cloud_runner, "_memory_loop", lambda: None)   # sampled by hand
    monkeypatch.setattr(cloud_runner, "_read_meminfo", lambda: f"MemAvailable: {6000 * MB} kB\n")
    monkeypatch.setattr(cloud_runner, "_in_flight_ids", lambda: [TURN, OTHER])
    cloud_runner.proc = tmp_path / "proc"
    return cloud_runner


def test_the_whole_tree_is_counted_at_its_peak_and_nothing_else(box):
    _proc(box.proc, 10, 1, "python3", 5)
    _proc(box.proc, 11, 10, "claude", 280)
    _proc(box.proc, 12, 11, "node", 100)
    _proc(box.proc, 13, 11, "node", 100, swap=15)
    _proc(box.proc, 99, 1, "claude", 9000)          # another turn's
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    _proc(box.proc, 14, 12, "pytest", 1500)
    box._sample_turn_memory()
    (box.proc / "14" / "status").unlink()
    box._sample_turn_memory()

    assert box._turn_memory_take(TURN) == {
        "peak_mb": 2000, "average_mb": 1000, "samples": 3, "processes_at_peak": 5,
        "turns_at_peak": 2, "box_available_min_mb": 6000,
        "top": [{"name": "pytest", "mb": 1500}, {"name": "claude", "mb": 280},
                {"name": "node", "mb": 215}, {"name": "python3", "mb": 5}], "servers": []}
    assert box._turn_memory_take(TURN) is None


def test_a_turn_in_its_own_unit_also_gets_the_kernels_peak(box, tmp_path):
    unit = f"system.slice/canopy-turn-{TURN}-1.service"
    (tmp_path / "cgroup" / unit).mkdir(parents=True)
    (tmp_path / "cgroup" / unit / "memory.peak").write_text(str(383 * 1024 * 1024))
    _proc(box.proc, 10, 1, "claude", 280, cgroup=f"0::/{unit}")
    # The runner's own unit is every turn's, so its peak says nothing about one.
    _proc(box.proc, 20, 1, "claude", 280)
    box._watch_turn_memory(TURN, 10)
    box._watch_turn_memory(OTHER, 20)
    box._sample_turn_memory()
    assert box._turn_memory_take(TURN)["unit_peak_mb"] == 383
    assert "unit_peak_mb" not in box._turn_memory_take(OTHER)


def test_what_a_turn_left_running_in_its_unit_is_its_own(box, tmp_path):
    """A test run whose shell was ended has no parent in the turn's tree. Machines ran out of
    memory with some 9 GiB in use that no turn was said to hold."""
    unit = tmp_path / "cgroup" / "system.slice" / f"canopy-turn-{TURN}-1.service"
    cgroup = f"0::/system.slice/{unit.name}"
    unit.mkdir(parents=True)
    _proc(box.proc, 10, 1, "claude", 280, cgroup=cgroup)
    _proc(box.proc, 50, 1, "pytest", 2000, cgroup=cgroup)
    _proc(box.proc, 51, 50, "python", 1000, cgroup=cgroup)
    (unit / "cgroup.procs").write_text("10\n50\n51\n")
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    assert box._TURN_MEMORY[TURN]["now_kb"] == 3280 * MB
    # The kernel's own figure where it gives one: shared memory once, and no files.
    (unit / "memory.stat").write_text(f"anon {2500 * MB * 1024}\nfile {9000 * MB * 1024}\nshmem {100 * MB * 1024}\n")
    (unit / "memory.swap.current").write_text(str(200 * MB * 1024))
    box._sample_turn_memory()
    assert box._TURN_MEMORY[TURN]["now_kb"] == 2800 * MB
    taken = box._turn_memory_take(TURN)
    assert taken["top"][0] == {"name": "pytest", "mb": 2000}


def test_the_most_a_turn_held_lately_is_kept_by_the_minute_and_not_on_disk(box, monkeypatch):
    at = [6000.0]
    monkeypatch.setattr(box.time, "monotonic", lambda: at[0])
    box._update_turn_state(TURN, pid=10)
    box._watch_turn_memory(TURN, 10)
    for mb in (400, 2500, 600):
        _proc(box.proc, 10, 1, "claude", mb)
        box._sample_turn_memory()
        at[0] += 5
    assert list(box._TURN_MEMORY[TURN]["recent"]) == [(100, 2500 * MB)]
    monkeypatch.setattr(box, "_read_meminfo", lambda: f"MemTotal: {16000 * MB} kB\nMemAvailable: {6000 * MB} kB\n")
    assert box._may_grow_back_kb() == 1900 * MB
    at[0] += box.GROW_BACK_MINUTES * 60
    assert box._may_grow_back_kb() == 0
    assert "recent" not in json.loads((box._turn_dir(TURN) / "turn.json").read_text())["memory"]


def test_every_finish_carries_it_and_a_kept_finish_keeps_it(box, monkeypatch):
    sent = []
    monkeypatch.setattr(box, "_api", lambda m, path, body=None, **kw: sent.append(body) or (200, {}))
    _proc(box.proc, 10, 1, "claude", 280)
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    box._post_finish(TURN, {"status": "failed"})
    box._post_finish(OTHER, {"status": "done"})
    assert sent[0]["status"] == "failed" and sent[0]["memory_use"]["peak_mb"] == 280
    assert sent[1] == {"status": "done"}


@pytest.fixture
def plugins(box, monkeypatch, tmp_path):
    """One installed plugin with a server started through npx and one through a launcher."""
    home = tmp_path / "home"
    root = home / "clones" / "ace"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"mcpServers": {
        "ace-gdrive": {"command": "npx", "args": ["tsx", "${CLAUDE_PLUGIN_ROOT}/mcp/google-drive-server.ts"]},
        "ace-ocs": {"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/mcp/lazy.mjs", "${CLAUDE_PLUGIN_ROOT}/mcp/ocs-server.ts"]},
        "labs": {"type": "http", "url": "https://labs.example.com"}}}))
    listing = home / ".claude" / "plugins" / "installed_plugins.json"
    listing.parent.mkdir(parents=True)
    listing.write_text(json.dumps({"plugins": {"ace@ace": [{"installPath": str(root)}]}}))
    monkeypatch.setattr(box.pathlib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(box, "_PLUGIN_SERVERS", (0, {}))
    # A turn run as its agent's own user sees the plugin elsewhere.
    return "/home/other/.claude/plugins/marketplace-manifests/ace/plugins/ace/mcp"


def _call(name):
    return [{"kind": "tool_start", "payload": {"name": name, "input": {}}}]


def test_a_turn_says_which_plugin_servers_it_started_and_called(box, plugins):
    _proc(box.proc, 10, 1, "claude", 280)
    _proc(box.proc, 11, 10, "npm exec tsx", 32)
    (box.proc / "11" / "cmdline").write_text(f"npm exec tsx {plugins}/google-drive-server.ts\0\0")
    _proc(box.proc, 12, 11, "node", 100)
    _proc(box.proc, 13, 10, "node", 19)
    (box.proc / "13" / "cmdline").write_text(f"node\0{plugins}/lazy.mjs\0{plugins}/ocs-server.ts\0")
    # What the agent itself runs is not a server, whatever its command names.
    _proc(box.proc, 14, 10, "bash", 3)
    (box.proc / "14" / "cmdline").write_text(f"bash\0-c\0cat {plugins}/ocs-server.ts\0")
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    for name in ("mcp__plugin_ace_ace-ocs__ocs_get_me", "mcp__plugin_ace_ace-ocs__ocs_get_me", "Bash"):
        box._note_server_calls(TURN, _call(name))
    assert box._turn_memory_take(TURN)["servers"] == [
        {"plugin": "ace", "name": "ace-gdrive", "mb": 132, "calls": 0},
        {"plugin": "ace", "name": "ace-ocs", "mb": 19, "calls": 2}]


def test_a_restarted_daemon_still_knows_what_was_called(box, plugins):
    box._update_turn_state(TURN, attempt="attempt-1")
    _proc(box.proc, 10, 1, "claude", 900)
    _proc(box.proc, 13, 10, "node", 19)
    (box.proc / "13" / "cmdline").write_text(f"node\0{plugins}/ocs-server.ts\0")
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    box._note_server_calls(TURN, _call("mcp__plugin_ace_ace-ocs__ocs_get_me"))
    box._sample_turn_memory()
    kept = box._read_json(box.TURN_STATE_ROOT / TURN / "turn.json")["memory"]
    box._TURN_MEMORY.clear()
    box._watch_turn_memory(TURN, 10, kept)
    box._sample_turn_memory()
    assert box._turn_memory_take(TURN)["servers"] == [{"plugin": "ace", "name": "ace-ocs", "mb": 19, "calls": 1}]


def test_a_restarted_daemon_goes_on_from_the_peak_already_seen(box):
    box._update_turn_state(TURN, attempt="attempt-1")
    _proc(box.proc, 10, 1, "claude", 900)
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    kept = box._read_json(box.TURN_STATE_ROOT / TURN / "turn.json")["memory"]

    box._TURN_MEMORY.clear()
    _proc(box.proc, 10, 1, "claude", 300)
    box._watch_turn_memory(TURN, 10, kept)
    box._sample_turn_memory()
    use = box._turn_memory_take(TURN)
    assert (use["peak_mb"], use["average_mb"], use["samples"]) == (900, 600, 2)


def _cpu(box, pid, seconds, *, started=100):
    ticks = int(seconds * box._CLOCK_TICKS)
    (box.proc / str(pid) / "stat").write_text(
        f"{pid} (a (b) c) S 1 " + " ".join(["0"] * 9) + f" {ticks} 0 0 0 20 0 1 0 {started} 0")


def test_a_turn_says_how_much_processor_it_used(box, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(box.time, "monotonic", lambda: clock[0])
    _proc(box.proc, 10, 1, "claude", 280)
    _proc(box.proc, 11, 10, "pytest", 100)
    _cpu(box, 10, 2)
    _cpu(box, 11, 1)
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    clock[0] = 5.0
    _cpu(box, 11, 11)                 # 10 s in 5 s: two processors
    box._sample_turn_memory()
    clock[0] = 10.0
    _cpu(box, 11, 1, started=900)     # another process, given the same pid
    box._sample_turn_memory()
    out = box._turn_memory_take(TURN)
    assert (out["cpu_seconds"], out["peak_cores_pct"]) == (14, 200)


def test_a_restarted_daemon_does_not_count_the_processor_twice(box):
    _proc(box.proc, 10, 1, "claude", 280)
    _cpu(box, 10, 30)
    box._watch_turn_memory(TURN, 10, kept={"cpu_s": 30.0})
    box._sample_turn_memory()
    _cpu(box, 10, 31)
    box._sample_turn_memory()
    assert box._turn_memory_take(TURN)["cpu_seconds"] == 31


def test_a_turn_with_no_state_gets_none_and_one_that_left_is_forgotten(box, monkeypatch):
    _proc(box.proc, 10, 1, "claude", 900)
    box._watch_turn_memory(TURN, 10)
    box._sample_turn_memory()
    assert not (box.TURN_STATE_ROOT / TURN).exists()
    monkeypatch.setattr(box, "_in_flight_ids", lambda: [])
    box._sample_turn_memory()
    assert box._TURN_MEMORY == {}


def test_an_adapter_with_no_relay_is_measured_too(box):
    """A confined turn's adapter is this process's own child, not a relay's."""
    agent = type("Agent", (), {"proc": type("P", (), {"pid": 10})(), "init_result": {}})()
    try:
        box._acp_register(TURN, agent)
        assert box._TURN_MEMORY[TURN]["pid"] == 10
        box._watch_turn_memory(OTHER, 20)
        box._acp_register(OTHER, agent)
        assert box._TURN_MEMORY[OTHER]["pid"] == 20, "the relay's tree holds the adapter's"
    finally:
        box._acp_unregister(TURN)
        box._acp_unregister(OTHER)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_a_real_process_is_read(cloud_runner):
    child = subprocess.Popen([sys.executable, "-c", "x = bytearray(60 << 20); print(1, flush=True); input()"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        child.stdout.readline()
        assert cloud_runner._process_memory()[child.pid][2] >= 60 * MB
    finally:
        child.kill()
        child.wait()
