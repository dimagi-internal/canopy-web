"""An installer's abandoned npm never holds a box out of claiming (canopy-web#3196).

`claude plugin install|update` runs `npm ci` in `<version>.tmp~<hex>`, gives up after 60s,
reports success, deletes the dir and leaves npm running. On egress-locked cloud-zdr-1
two of them (~1.5 GiB each) left 0.1 GiB free, under the 1.0 GiB claim floor. Three
defences, each tested here: the bootstrap's process group is swept when it exits, the
claim gate reaps stray npm before it reads the floor, and npm runs offline on a locked box.
"""
from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys
import time

import pytest

UID = os.getuid()


def _proc(root: pathlib.Path, pid: int, *, ppid: int = 1, cmd: str = "npm ci", cwd: str = "/x",
          start_ticks: int = 0, rss_kb: int = 1_500_000) -> None:
    d = root / str(pid)
    d.mkdir(parents=True)
    # comm may hold spaces and parens; fields after ")" are state, ppid, …, starttime (22nd).
    rest = ["S", str(ppid)] + ["0"] * 17 + [str(start_ticks)] + ["0"] * 5
    (d / "stat").write_text(f"{pid} (npm ci) " + " ".join(rest))
    (d / "cmdline").write_text(cmd.replace(" ", "\0") + "\0")
    (d / "status").write_text(f"Name:\tnpm ci\nVmRSS:\t{rss_kb} kB\n")
    (d / "cwd").symlink_to(cwd)


@pytest.fixture
def proc(tmp_path):
    root = tmp_path / "proc"
    root.mkdir()
    (root / "uptime").write_text("10000.00 1.00\n")
    return root


def test_npm_in_a_deleted_staging_dir_is_stray_with_its_children(cloud_runner, proc, tmp_path):
    plugins = tmp_path / "home" / ".claude" / "plugins"
    gone = f"{plugins}/cache/canopy/canopy/0.2.979.tmp~25e5f9ea (deleted)"
    _proc(proc, 759886, cwd=gone, start_ticks=100 * 6000)
    _proc(proc, 759900, ppid=759886, cmd="node install.js", cwd="/y")
    _proc(proc, 759901, ppid=759900, cmd="sh -c x", cwd="/y")
    _proc(proc, 800, cmd="python3 cloud_runner.py", cwd=gone)  # not npm: left alone
    hits = cloud_runner.find_stray_npm(proc=proc, uid=UID, plugins=plugins)
    assert [(h["pid"], sorted(h["kids"]), h["cwd"], h["why"]) for h in hits] == [
        (759886, [759900, 759901], gone, "its directory was deleted")]
    assert hits[0]["rss_kb"] == 1_500_000
    assert hits[0]["age"] == pytest.approx(10000 - 6000, abs=1)


def test_npm_in_the_plugin_cache_is_stray_only_past_every_installer_timeout(cloud_runner, proc,
                                                                            tmp_path):
    plugins = tmp_path / ".claude" / "plugins"
    tck = os.sysconf("SC_CLK_TCK")
    _proc(proc, 11, cmd="node /usr/lib/node_modules/npm/bin/npm-cli.js install",
          cwd=f"{plugins}/cache/canopy/canopy/0.2.982", start_ticks=int(1000 * tck))  # 9000s
    _proc(proc, 12, cwd=f"{plugins}/cache/canopy/canopy/0.2.982",
          start_ticks=int(9900 * tck))  # 100s: an installer may still be waiting
    _proc(proc, 13, cwd="/home/u/work/frontend", start_ticks=0)  # a turn's own npm: never
    hits = cloud_runner.find_stray_npm(proc=proc, uid=UID, plugins=plugins, max_age=900)
    assert [h["pid"] for h in hits] == [11]
    assert "past every installer's timeout" in hits[0]["why"]


def test_another_users_npm_is_never_touched(cloud_runner, proc, tmp_path):
    _proc(proc, 21, cwd="/gone (deleted)")
    assert cloud_runner.find_stray_npm(proc=proc, uid=UID + 1, plugins=tmp_path) == []


def test_no_proc_means_nothing_to_reap(cloud_runner, tmp_path):
    assert cloud_runner.find_stray_npm(proc=tmp_path / "nope", uid=UID) == []


def test_reaping_kills_npm_and_its_children_and_reports_on_the_health_check(
        cloud_runner, monkeypatch):
    hit = {"pid": 759886, "age": 3540.0, "rss_kb": 1_572_864, "kids": [759900],
           "cwd": "/home/u/.claude/plugins/cache/canopy/canopy/0.2.979.tmp~25e5f9ea (deleted)",
           "why": "its directory was deleted"}
    monkeypatch.setattr(cloud_runner, "find_stray_npm", lambda **kw: [dict(hit)])
    killed = []
    monkeypatch.setattr(cloud_runner.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(cloud_runner, "_STRAY_NPM", {"scanned": 0.0, "reaped_at": 0.0, "detail": ""})
    cloud_runner._reap_stray_npm_if_due(force=True)
    assert killed == [(759900, signal.SIGKILL), (759886, signal.SIGKILL)]
    check = cloud_runner._HEALTH["npm_reaper"]
    assert check["status"] == "warn"
    assert check["detail"].startswith("reaped 1 stray npm (1.5 GiB) at ")
    assert "pid 759886, 59m, its directory was deleted" in check["detail"]

    # Nothing new: still amber, naming the last reap, until STRAY_NPM_WARN_SECONDS pass.
    monkeypatch.setattr(cloud_runner, "find_stray_npm", lambda **kw: [])
    cloud_runner._reap_stray_npm_if_due(force=True)
    assert cloud_runner._HEALTH["npm_reaper"]["detail"] == check["detail"]
    cloud_runner._STRAY_NPM["reaped_at"] = time.time() - cloud_runner.STRAY_NPM_WARN_SECONDS - 1
    cloud_runner._reap_stray_npm_if_due(force=True)
    assert cloud_runner._HEALTH["npm_reaper"] == {"name": "npm_reaper", "status": "ok",
                                                   "detail": "no stray npm"}


def test_the_scan_is_throttled_unless_memory_is_short(cloud_runner, monkeypatch):
    scans = []
    monkeypatch.setattr(cloud_runner, "reap_stray_npm", lambda: scans.append(1) or [])
    monkeypatch.setattr(cloud_runner, "_STRAY_NPM", {"scanned": 0.0, "reaped_at": 0.0, "detail": ""})
    cloud_runner._reap_stray_npm_if_due()
    cloud_runner._reap_stray_npm_if_due()
    assert len(scans) == 1
    cloud_runner._reap_stray_npm_if_due(force=True)
    assert len(scans) == 2


def test_the_claim_gate_reaps_before_it_reads_the_memory_floor(cloud_runner, monkeypatch):
    """The cloud-zdr-1 incident: 0.1 GiB free until the strays go, 3.2 GiB after."""
    free = {"kb": 100 * 1024}
    monkeypatch.setattr(cloud_runner, "_read_meminfo",
                        lambda: f"MemTotal: 3900000 kB\nMemAvailable: {free['kb']} kB\n")
    monkeypatch.setattr(cloud_runner, "MAX_CONCURRENT_TURNS", 2)
    monkeypatch.setattr(cloud_runner, "_NOT_CLAIMING_SINCE", None)
    forced = []

    def reap(*, force=False):
        forced.append(force)
        free["kb"] = int(3.2 * 1024 * 1024)

    monkeypatch.setattr(cloud_runner, "_reap_stray_npm_if_due", reap)
    with cloud_runner._TURNS_LOCK:
        cloud_runner._IN_FLIGHT.clear()
    claiming, reason, detail = cloud_runner.claim_gate()
    assert forced == [True]
    assert (claiming, reason) == (True, "")
    assert detail == "claiming · 0/2 turns in flight · 3.2 GiB free"


@pytest.mark.skipif(sys.platform == "win32", reason="process groups")
def test_what_a_bootstrap_leaves_in_its_process_group_dies_with_it(cloud_runner, tmp_path):
    """The real mechanism: the leftover is still in the caller's group after it exits
    (Claude Code spawns npm without detaching it), so sweeping the group reaches it."""
    pidfile = tmp_path / "left.pid"
    rc, tail = cloud_runner._run_teed(
        ["sh", "-c", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}; echo done"],
        env=dict(os.environ), timeout=30)
    assert (rc, tail) == (0, ["done"])
    left = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(left, 0)
        except ProcessLookupError:
            break
        # A zombie until init reaps it: gone from the group is what matters.
        if subprocess.run(["ps", "-o", "stat=", "-p", str(left)], capture_output=True,
                          text=True).stdout.strip().startswith("Z"):
            break
        time.sleep(0.1)
    else:
        os.kill(left, signal.SIGKILL)
        pytest.fail("the bootstrap's leftover outlived it")


def test_a_clean_exit_with_nothing_left_sweeps_quietly(cloud_runner, monkeypatch):
    logged = []
    monkeypatch.setattr(cloud_runner, "_log", logged.append)
    assert cloud_runner._run_teed(["true"], env=dict(os.environ), timeout=30) == (0, [])
    assert logged == []


def test_npm_runs_offline_on_an_egress_locked_box_only(cloud_runner):
    locked = {"RUNNER_EGRESS": "locked"}
    cloud_runner._npm_offline_when_locked(locked)
    assert locked["npm_config_offline"] == "true"
    mine = {"RUNNER_EGRESS": "locked", "npm_config_offline": "false"}
    cloud_runner._npm_offline_when_locked(mine)
    assert mine["npm_config_offline"] == "false"  # an operator's explicit choice stands
    open_box = {"RUNNER_EGRESS": ""}
    cloud_runner._npm_offline_when_locked(open_box)
    assert "npm_config_offline" not in open_box


def test_main_makes_npm_offline_before_anything_runs(cloud_runner):
    import inspect
    src = inspect.getsource(cloud_runner.main)
    assert src.index("_npm_offline_when_locked()") < src.index("pair_or_load()")
