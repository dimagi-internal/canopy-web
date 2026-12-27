"""A cloud runner must not fill its own disk — and must say so before it does.

~/.claude/plugins/cache holds every plugin version ever installed, plus npm/uv
download caches, and a full disk goes unreported until turns fail on writes.
Three defences, one test group each: bootstrap prunes the caches (prune_caches.py,
step 4b), the heartbeat health carries a `disk` check (warn 80%, fail 90%), and
the template's root volume is a parameter defaulting to 40 GB.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import time
import subprocess
import sys
from collections import namedtuple

import pytest

from _bash import BASH, _fn

EC2 = pathlib.Path(__file__).resolve().parent.parent


def _prune():
    spec = importlib.util.spec_from_file_location("prune_caches", EC2 / "prune_caches.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["prune_caches"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    # Never prune the test machine's real uv / pre-commit caches.
    mod._real_prune_uv = mod.prune_uv
    mod.prune_uv = lambda **kw: None
    mod.prune_precommit = lambda **kw: None
    return mod


def _cache(home: pathlib.Path, versions: dict[str, list[str]], installed: dict[str, str] | None):
    """versions: {"mp/plugin": [v_oldest, ..., v_newest]}; installed: {"mp/plugin": v}."""
    plugins = home / ".claude" / "plugins"
    for key, vs in versions.items():
        for i, v in enumerate(vs):
            d = plugins / "cache" / key / v
            d.mkdir(parents=True)
            (d / "f").write_text("x" * 100)
            os.utime(d, (1_000_000 + i, 1_000_000 + i))
    if installed is not None:
        record = {"version": 2, "plugins": {
            f"{key.split('/')[1]}@{key.split('/')[0]}": [
                {"scope": "user", "installPath": str(plugins / "cache" / key / v), "version": v}]
            for key, v in installed.items()}}
        (plugins / "installed_plugins.json").write_text(json.dumps(record))
    return plugins / "cache"


def _left(cache: pathlib.Path, key: str) -> set[str]:
    return {p.name for p in (cache / key).iterdir()}


def test_keeps_the_installed_version_and_the_newest_one_other(tmp_path):
    mod = _prune()
    vs = [f"0.2.{n}" for n in range(500, 533)]  # 33 versions, as on the box
    cache = _cache(tmp_path, {"canopy/canopy": vs, "ace/ace": ["a", "b"]},
                   {"canopy/canopy": "0.2.510", "ace/ace": "b"})
    mod.main(["--home", str(tmp_path), "--npm-max-mb", "999999"])
    assert _left(cache, "canopy/canopy") == {"0.2.510", "0.2.532"}
    assert _left(cache, "ace/ace") == {"a", "b"}, "under the margin: nothing to prune"


def test_a_version_a_live_session_uses_is_kept(tmp_path):
    """canopy releases several times a day: a turn can be three versions behind the installed one."""
    mod = _prune()
    cache = _cache(tmp_path, {"canopy/canopy": [f"v{n}" for n in range(6)]}, {"canopy/canopy": "v5"})
    me = os.getpid()
    started = pathlib.Path(f"/proc/{me}/stat")
    if not started.exists():
        pytest.skip("needs /proc")
    start = started.read_text().rsplit(")", 1)[1].split()[19]
    for version, pid, said in (("v0", me, start), ("v1", 999999999, start), ("v2", me, "1")):
        mark = cache / "canopy/canopy" / version / ".in_use" / str(pid)
        mark.parent.mkdir()
        mark.write_text(json.dumps({"pid": pid, "procStart": said}))
        os.utime(mark.parent.parent, (1_000_000, 1_000_000))
    mod.main(["--home", str(tmp_path), "--npm-max-mb", "999999"])
    assert _left(cache, "canopy/canopy") == {"v0", "v4", "v5"}, "v1's session ended; v2's pid is another process"


def test_an_unreadable_install_record_prunes_nothing(tmp_path):
    """Guessing what is installed is how a prune deletes the plugin a turn loads."""
    mod = _prune()
    cache = _cache(tmp_path, {"canopy/canopy": [f"v{n}" for n in range(10)]}, None)
    (tmp_path / ".claude" / "plugins" / "installed_plugins.json").write_text("{not json")
    mod.main(["--home", str(tmp_path), "--npm-max-mb", "999999"])
    assert len(_left(cache, "canopy/canopy")) == 10


def test_dry_run_deletes_nothing(tmp_path):
    mod = _prune()
    cache = _cache(tmp_path, {"canopy/canopy": [f"v{n}" for n in range(10)]},
                   {"canopy/canopy": "v9"})
    mod.main(["--home", str(tmp_path), "--dry-run"])
    assert len(_left(cache, "canopy/canopy")) == 10


def test_npm_cache_is_cleaned_only_past_the_threshold(tmp_path, monkeypatch):
    mod = _prune()
    cacache = tmp_path / ".npm" / "_cacache"
    cacache.mkdir(parents=True)
    (cacache / "blob").write_bytes(b"x" * (2 * 2**20))
    ran = []
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    mod.prune_npm(tmp_path, max_mb=10, dry_run=False)
    assert ran == []
    mod.prune_npm(tmp_path, max_mb=1, dry_run=False)
    assert ran == [["npm", "cache", "clean", "--force"]]


def _uv_cache(home, monkeypatch, mb):
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    cache = home / ".cache" / "uv"
    cache.mkdir(parents=True)
    (cache / "wheel").write_bytes(b"x" * (mb * 2**20))
    return cache


def test_uv_cache_past_its_cap_is_cleared_only_when_idle(tmp_path, monkeypatch):
    """`uv cache prune` keeps every version anything references, so the cache only
    grows; between turns (the runner's sweep passes --idle) a big one is cleared."""
    mod = _prune()
    _uv_cache(tmp_path, monkeypatch, 3)
    ran = []
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    mod._real_prune_uv(home=tmp_path, dry_run=False, idle=False, max_mb=1)
    assert ran == [["uv", "cache", "prune"]]  # bootstrap: turns may be installing
    ran.clear()
    mod._real_prune_uv(home=tmp_path, dry_run=False, idle=True, max_mb=10)
    assert ran == [["uv", "cache", "prune"]]  # under the cap
    ran.clear()
    mod._real_prune_uv(home=tmp_path, dry_run=False, idle=True, max_mb=1)
    assert ran == [["uv", "cache", "clean"]]


def test_uv_dry_run_runs_nothing(tmp_path, monkeypatch):
    mod = _prune()
    _uv_cache(tmp_path, monkeypatch, 3)
    ran = []
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    assert mod._real_prune_uv(home=tmp_path, dry_run=True, idle=True, max_mb=1) >= 3 * 2**20
    assert ran == []


def test_the_runners_sweep_prunes_as_idle(cloud_runner, monkeypatch, tmp_path):
    script = tmp_path / "runner" / "ec2" / "prune_caches.py"
    script.parent.mkdir(parents=True)
    script.write_text("")
    monkeypatch.setattr(cloud_runner, "RUNNER_SRC_DIR", str(tmp_path))
    ran = []
    monkeypatch.setattr(cloud_runner.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    cloud_runner._prune_caches()
    assert ran and ran[0][-1] == "--idle"


def test_a_failing_step_never_fails_the_prune(tmp_path, monkeypatch):
    mod = _prune()
    monkeypatch.setattr(mod, "prune_plugins", lambda *a, **k: 1 / 0)
    assert mod.main(["--home", str(tmp_path)]) == 0


@pytest.mark.skipif(BASH is None, reason="needs bash 4+")
def test_bootstrap_prunes_after_the_plugin_updates_and_only_on_a_full_run(tmp_path):
    """After step 4 (so the version just installed is recorded and kept), and not
    on the --credentials-only timer pass, which can run while a turn is live."""
    log = tmp_path / "order"
    stubs = "\n".join(
        f'{name}() {{ echo {name} >> "{log}"; }}'
        for name in ("step1_tooling", "step2_gog_config", "step3_agents",
                     "step4_claude_plugins", "step4b_prune_caches", "step5_summary",
                     "reinstall_cli_from_marketplace_clone", "log"))
    # Step 4 (the CLI) before step 3: `canopy agent prepare` IS the CLI.
    for flag, expected in ((0, ["step1_tooling", "step2_gog_config", "step4_claude_plugins",
                                "step3_agents", "step4b_prune_caches", "step5_summary"]),
                           (1, ["step2_gog_config", "reinstall_cli_from_marketplace_clone",
                                "step3_agents"])):
        log.write_text("")
        script = f"{stubs}\nCREDENTIALS_ONLY={flag}\n{_fn('main')}\nmain\n"
        subprocess.run([BASH, "-c", script], check=True, timeout=30)
        assert [x for x in log.read_text().split() if x != "log"] == expected


# --- the health check -------------------------------------------------------------

Usage = namedtuple("Usage", "total used free")


@pytest.mark.parametrize("pct,status", [(50, "ok"), (79, "ok"), (80, "warn"), (89, "warn"),
                                        (90, "fail"), (100, "fail")])
def test_disk_check_thresholds(cloud_runner, monkeypatch, pct, status):
    total = 40 * 2**30
    monkeypatch.setattr(cloud_runner.shutil, "disk_usage",
                        lambda p: Usage(total, total * pct // 100, total - total * pct // 100))
    monkeypatch.setattr(cloud_runner, "_slow_checks", lambda: None)
    by = {c["name"]: c for c in cloud_runner.health_report()["checks"]}
    assert by["disk"]["status"] == status
    assert f"{pct}% used" in by["disk"]["detail"]


def test_disk_check_is_reported_before_bootstrap(cloud_runner, monkeypatch):
    """A full disk is often WHY bootstrap never finishes; it cannot wait for it."""
    monkeypatch.setattr(cloud_runner, "_BOOTSTRAPPED_AT", 0.0)
    monkeypatch.setattr(cloud_runner, "_slow_checks", lambda: None)
    names = {c["name"] for c in cloud_runner.health_report()["checks"]}
    assert "disk" in names


def test_an_unreadable_disk_is_a_warning_not_a_lost_beat(cloud_runner, monkeypatch):
    def boom(p):
        raise OSError("nope")
    monkeypatch.setattr(cloud_runner.shutil, "disk_usage", boom)
    monkeypatch.setattr(cloud_runner, "_slow_checks", lambda: None)
    by = {c["name"]: c for c in cloud_runner.health_report()["checks"]}
    assert by["disk"]["status"] == "warn"


def _at(cloud_runner, monkeypatch, pct: int, record: dict | None, tmp_path) -> dict:
    total = 40 * 2**30
    monkeypatch.setattr(cloud_runner.shutil, "disk_usage",
                        lambda p: Usage(total, total * pct // 100, total - total * pct // 100))
    monkeypatch.setattr(cloud_runner, "_slow_checks", lambda: None)
    monkeypatch.setattr(cloud_runner, "DISK_USAGE_DIR", tmp_path)
    if record is not None:
        cloud_runner._disk_usage_file("").write_text(json.dumps(record))
    return {c["name"]: c for c in cloud_runner.health_report()["checks"]}["disk"]


USE = {"agents": [{"agent": "ada", "sessions_mb": 20 * 1024, "caches_mb": 15 * 1024, "other_mb": 0}],
       "sessions": [], "session_count": 0, "shared_mb": 8 * 1024, "folders": [{"name": "/tmp", "mb": 12 * 1024}]}


def test_a_full_disk_says_where_the_space_is(cloud_runner, monkeypatch, tmp_path):
    """A runner cannot read its agents' homes; root measured them."""
    disk = _at(cloud_runner, monkeypatch, 89, {"at": time.time(), **USE}, tmp_path)
    assert disk["status"] == "warn"
    assert "largest: ada 35.0 GiB, /tmp 12.0 GiB, the runner's own files 8.0 GiB" in disk["detail"]


def _fill(path: pathlib.Path, mb: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * mb * 2**20)


SID, SID2 = "633a89ff-fa04-415b-aef9-c0998e0bc027", "c42638ab-f910-4ad0-9375-6350019dd297"


@pytest.fixture
def machine(cloud_runner, monkeypatch, tmp_path):
    """A machine of one runner: ada's folders on root's side, and an older chat in the runner's home."""
    turns, home = tmp_path / "turns", tmp_path / "home" / "cu-dimagi"
    ada = turns / "dimagi" / "agents" / "ada"
    _fill(ada / "session" / SID / "deep" / "er" / "video.mp4", 30)
    _fill(ada / "transcripts" / f"-home-cu-dimagi-work-sessions-{SID}" / "a.jsonl", 4)
    _fill(ada / "tmp" / f"-home-cu-dimagi-work-sessions-{SID}" / "tmp" / "b", 6)
    _fill(ada / "tmp" / "-home-cu-dimagi-work-agents-ada-7c612d72" / "tmp" / "clone" / "node_modules" / "m", 25)
    _fill(ada / "agent" / "_" / "clone", 5)
    _fill(turns / "dimagi" / "home" / "ada" / ".cache" / "uv" / "w", 7)
    _fill(turns / "dimagi" / "home" / "ada" / "notes", 3)
    os.link(turns / "dimagi" / "home" / "ada" / ".cache" / "uv" / "w", ada / "session" / SID / "linked")
    _fill(turns / "dimagi" / "share" / "p", 2)
    _fill(home / "work" / "sessions" / SID2 / "f", 21)
    _fill(home / ".local" / "f", 9)
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    monkeypatch.setattr(cloud_runner, "DISK_USAGE_DIR", tmp_path)
    monkeypatch.setattr(cloud_runner, "RUNNER_INSTANCE", "dimagi")
    monkeypatch.setattr(cloud_runner, "_disk_runners", lambda: [{"id": "dimagi", "home": str(home), "gid": os.getgid()}])
    return tmp_path


def _near(got: int, want: int) -> bool:
    return want <= got <= want + 1      # a folder itself takes a few KB


def test_the_disk_is_measured_by_agent_and_session(cloud_runner, monkeypatch, machine):
    real = cloud_runner._du
    monkeypatch.setattr(cloud_runner, "_du", lambda paths, *a: real([p for p in paths if str(machine) in p], *a))
    assert cloud_runner.measure_disk_main() == 0
    doc = cloud_runner._disk_usage()
    (ada,) = doc["agents"]
    assert ada["agent"] == "ada" and doc["session_count"] == 2 and not doc["partial"]
    # A file linked from two places counts once, for the session.
    assert _near(ada["sessions_mb"], 41) and _near(ada["caches_mb"], 0) and _near(ada["other_mb"], 8)
    assert _near(ada["temp_mb"], 6 + 25)     # a chat's /tmp, and a dispatched turn's, which no session names
    assert [(s["session"], s["agent"]) for s in doc["sessions"]] == [(SID, "ada"), (SID2, "")]
    assert _near(doc["sessions"][0]["mb"], 47) and _near(doc["sessions"][1]["mb"], 21)
    assert _near(doc["shared_mb"], 11)
    assert cloud_runner._disk_usage_file("dimagi").stat().st_mode & 0o007 == 0, "not every user's to read"
    # Not again until it is due, and later still when one took long.
    monkeypatch.setattr(cloud_runner, "_du", lambda *a: pytest.fail("measured again at once"))
    assert cloud_runner.measure_disk_main() == 0


def test_what_the_machines_other_runners_hold_is_one_number(cloud_runner, monkeypatch, machine):
    """45 GB of a shared machine was named nowhere: most of it the other runner's."""
    _fill(machine / "turns" / "other" / "agents" / "theirs" / "tmp" / "-c" / "f", 12)
    _fill(machine / "turns" / "other" / "home" / "theirs" / "f", 4)
    _fill(machine / "home" / "cu-other" / "f", 3)
    both = [*cloud_runner._disk_runners(),
            {"id": "other", "home": str(machine / "home" / "cu-other"), "gid": os.getgid()}]
    monkeypatch.setattr(cloud_runner, "_disk_runners", lambda: both)
    monkeypatch.setattr(cloud_runner, "_SYSTEM_FOLDERS", ())
    real = cloud_runner._du
    monkeypatch.setattr(cloud_runner, "_du", lambda paths, *a: real([p for p in paths if str(machine) in p], *a))
    assert cloud_runner.measure_disk_main() == 0
    doc = cloud_runner._disk_usage()
    assert _near(doc["other_runners_mb"], 19) and "theirs" not in json.dumps(doc)
    theirs = json.loads(cloud_runner._disk_usage_file("other").read_text())
    assert [a["agent"] for a in theirs["agents"]] == ["theirs"] and theirs["other_runners_mb"] > 80


def test_the_system_is_measured_without_the_agents_folders_in_it(cloud_runner, monkeypatch, tmp_path):
    asked = tmp_path / "asked"
    du = tmp_path / "bin" / "du"
    du.parent.mkdir()
    du.write_text(f'#!/bin/sh\necho "$@" >> {asked}\nprintf "2048\\t/var\\n"\n')
    du.chmod(0o755)
    monkeypatch.setenv("PATH", f"{du.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", "/var/lib/canopy-turns")
    assert cloud_runner._du(["/var"], 5, 0) == ({"/var": 2048}, False)
    cloud_runner._du(["/var/lib/canopy-turns/dimagi/share"], 5, 0)
    first, second = asked.read_text().splitlines()
    assert "--exclude=/var/lib/canopy-turns" in first and "--exclude" not in second


def test_a_pass_out_of_time_is_finished_by_the_next_ones(cloud_runner, monkeypatch, tmp_path):
    clock, asked = [0.0], []
    monkeypatch.setattr(cloud_runner, "DISK_USAGE_DIR", tmp_path)
    monkeypatch.setattr(cloud_runner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cloud_runner.time, "time", lambda: 1000 + clock[0])

    def du(paths, limit, depth):
        asked.append(paths[0])
        clock[0] += min(limit, 400)
        return {paths[0]: 1}, limit < 400
    monkeypatch.setattr(cloud_runner, "_du", du)
    parts = {name: ([f"/{name}"], 0) for name in "abc"}
    assert cloud_runner._measure_parts(parts) == ({"/a": 1, "/b": 1}, True)     # b was cut, c not reached
    assert cloud_runner._measure_parts(parts)[1] is True        # b whole; c in what was left
    assert cloud_runner._measure_parts(parts) == ({"/a": 1, "/b": 1, "/c": 1}, False)
    assert asked == ["/a", "/b", "/b", "/c", "/c", "/a"]        # a was cut, and kept its whole answer
    assert cloud_runner._measure_parts({"a": parts["a"]}) == ({"/a": 1}, False)      # b and c are gone


def test_a_measurement_cut_short_keeps_what_it_has_and_says_so(cloud_runner, monkeypatch, tmp_path):
    du = tmp_path / "bin" / "du"
    du.parent.mkdir()
    du.write_text("#!/bin/sh\nprintf '2048\\t/x/a\\n'\nexec sleep 30\n")
    du.chmod(0o755)
    monkeypatch.setenv("PATH", f"{du.parent}:{os.environ['PATH']}")
    assert cloud_runner._du(["/x"], 0.5) == ({"/x/a": 2048}, True)


def test_a_measurement_goes_with_one_sample_only(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner, "DISK_USAGE_DIR", tmp_path)
    file = cloud_runner._disk_usage_file("")
    file.write_text(json.dumps({"at": time.time(), "took_s": 40, "partial": False, **USE}))
    sampler = cloud_runner._MachineSampler()
    assert sampler.sample()["disk_use"]["agents"] == USE["agents"]
    assert "disk_use" not in sampler.sample()
    file.write_text(json.dumps({"at": 1, **USE}))
    assert "disk_use" not in cloud_runner._MachineSampler().sample()


def test_what_the_agents_sweeps_did_is_reported(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path))
    monkeypatch.setattr(cloud_runner, "RUNNER_INSTANCE", "dimagi")
    assert cloud_runner._home_sweeps_note() == ""
    (tmp_path / "dimagi").mkdir()
    (tmp_path / "dimagi" / "sweeps.json").write_text(json.dumps(
        {"ada": {"freed": 3 * 2**20, "kept": 2}, "eva": {"freed": 0, "kept": 0, "error": "refused"}}))
    (tmp_path / "dimagi" / "tmp-sweep.json").write_text(json.dumps({"at": 1, "freed": 9 * 2**20, "conversations": 4}))
    note = cloud_runner._home_sweeps_note()
    assert note.endswith("Idle conversations' /tmp: 9 MB freed from 4")
    assert "2 swept, 3 MB freed" in note and "git work: ada 2" in note and "not swept: eva (refused)" in note


def test_a_stale_or_missing_record_is_not_quoted(cloud_runner, monkeypatch, tmp_path):
    assert "largest" not in _at(cloud_runner, monkeypatch, 89, None, tmp_path)["detail"]
    old = {"at": 1, **USE}
    assert "largest" not in _at(cloud_runner, monkeypatch, 89, old, tmp_path)["detail"]


def test_a_disk_below_warn_does_not_read_the_record(cloud_runner, monkeypatch, tmp_path):
    record = {"at": time.time(), **USE}
    disk = _at(cloud_runner, monkeypatch, 50, record, tmp_path)
    assert disk["status"] == "ok" and "largest" not in disk["detail"]


def test_the_volume_is_a_parameter_defaulting_to_40():
    text = (EC2 / "runner.cfn.yaml").read_text()
    assert "VolumeSize: !Ref VolumeSize" in text
    block = text[text.index("  VolumeSize:\n"):]
    assert "Default: 40" in block[:200]


def test_downloads_nobody_used_for_two_weeks_go_and_the_rest_stay(tmp_path):
    pc = _prune()
    old = time.time() - 20 * 86400

    def _dir(rel, when):
        f = tmp_path / rel / "bin" / "tool"
        f.parent.mkdir(parents=True)
        f.write_text("x" * 100)
        os.utime(f, (when, when))
        return tmp_path / rel

    stale = [_dir(".cache/ms-playwright/chromium-1200", old), _dir(".npm/_npx/aaa", old)]
    used = _dir(".cache/ms-playwright/chromium-1255", old)
    os.utime(used / "bin" / "tool", (time.time(), old))  # installed long ago, read today
    links = _dir(".cache/ms-playwright/.links", old)     # Playwright's own record
    empty = tmp_path / ".npm/_npx/bbb"
    empty.mkdir()

    pc.prune_unused(tmp_path, dry_run=True)
    assert all(d.is_dir() for d in stale)
    assert pc.prune_unused(tmp_path, dry_run=False) == 200
    assert not any(d.exists() for d in stale)
    assert used.is_dir() and links.is_dir() and empty.is_dir()
