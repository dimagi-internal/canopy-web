"""Box features: what a runner administrator switches on for ONE runner of a box from canopy-web
(the shared toolchain, turn users), read by root with the egress answer and applied to that
runner alone; the box checks itself, and the runner reports what it found.

Nobody needs a shell on the box for any of it (agents have none: the fleet's IAM guardrail)."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import time

import pytest
import turn_self_check
import turn_upkeep

EC2 = pathlib.Path(__file__).resolve().parent.parent
BOX = {"RUNNER_NAME": "fleet-1-a", "RUNNER_WORKSPACE": "dimagi", "CANOPY_BASE_URL": "https://canopy.dimagi.com",
       "RUNNERS": "tree:dimagi,tree:marshellis"}
RUNNERS = [{"id": "dimagi", "uid": 1001, "gid": 1001, "name": "fleet-1-a", "kind": "tree", "slug": "",
            "workspace": "dimagi", "user": "cu-dimagi", "home": "/home/cu-dimagi"},
           {"id": "marshellis", "uid": 1002, "gid": 1002, "name": "fleet-1-a-marshellis", "kind": "tree", "slug": "",
            "workspace": "marshellis", "user": "cu-marshellis", "home": "/home/cu-marshellis"}]
ON = {"shared_env": True, "turn_users": True}


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")


def _apply(cr, tmp_path, server, *, boot=False, idle=True, hands_off=0, signalled=None, stale=False,
           shared_stale=False, aws_stale=False):
    # `hand_off`, `kill` and the `*_stale` checks are ALWAYS stubbed: RUNNERS' homes and the broker's
    # folder are real paths on a runner box, and the real ones would find, and signal, that
    # box's own supervisor, or read its installed broker.
    run = Recorder()
    cr.apply_egress(BOX, RUNNERS, boot=boot, run=run, chown=lambda *a: None, etc=tmp_path, systemd=tmp_path,
                    fetch=lambda: server, idle=lambda u: idle,
                    hand_off=lambda u: hands_off if u["id"] == "dimagi" else 0,
                    kill=lambda pid, sig: (signalled if signalled is not None else []).append((pid, sig)),
                    broker_stale=lambda: stale, shared_stale=lambda: shared_stale,
                    aws_stale=lambda: aws_stale)
    return run


def _env(tmp_path, rid) -> dict:
    return dict(line.split("=", 1) for line in (tmp_path / f"{rid}.env").read_text().splitlines() if "=" in line)


# ── what one runner is told ───────────────────────────────────────────────────

def test_a_feature_switches_on_its_flag_for_that_runner_only(cloud_runner):
    mine = cloud_runner.box_for_runner(BOX, {"features": ON})
    assert mine["RUNNER_SHARED_ENV"] == "1" and mine["RUNNER_TURN_USERS"] == "1"
    assert "RUNNER_TURN_USERS" not in cloud_runner.box_for_runner(BOX, {"features": {}})
    assert cloud_runner.box_for_runner(BOX, None) == BOX


def test_canopy_web_cannot_switch_off_what_box_env_says(cloud_runner):
    box = {**BOX, "RUNNER_TURN_USERS": "1"}
    assert cloud_runner.box_for_runner(box, {"features": {"turn_users": False}})["RUNNER_TURN_USERS"] == "1"


@pytest.mark.parametrize("said", [None, {"features": {}}, {"features": ON}, {"features": {"shared_env": False}}])
@pytest.mark.parametrize("mode", ["sensitive_data", "a typo"])
def test_a_sensitive_data_box_always_has_the_shared_toolchain_and_never_turn_users(cloud_runner, said, mode):
    """Its egress lock closes the npm registry, so without root's build its Claude Code stayed the
    one it was built with. canopy-web can neither take that away nor add turn users."""
    box = {**BOX, "RUNNER_DATA_MODE": mode}
    assert cloud_runner.box_for_runner(box, said) == {**box, "RUNNER_SHARED_ENV": "1"}


def test_a_sensitive_data_boxs_runner_stays_locked_and_takes_roots_tools(cloud_runner):
    box = cloud_runner.box_for_runner({**BOX, "RUNNER_DATA_MODE": "sensitive_data"}, None)
    env = cloud_runner.runner_env(RUNNERS[0], RUNNERS, box, uid=1001, locked=True)
    assert env["PATH"].startswith(f"{cloud_runner.SHARED_ENV_PREFIX}/current/tools:")
    assert env["RUNNER_EGRESS"] and env["RUNNER_DATA_MODE"] == "sensitive_data"
    assert "RUNNER_TURN_USERS" not in env


def test_the_boxs_toolchain_is_checked_once_for_each_refresh_asked(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    monkeypatch.setattr(cloud_runner, "install_shared_env", lambda box, run=None: None)
    monkeypatch.setattr(cloud_runner, "install_turn_broker", lambda box, run=None: None)
    build = ["systemctl", "start", "--no-block", "canopy-shared-env.service"]
    on = {"features": {"shared_env": True, "turn_users": False}}

    def sync(refresh, **kw):
        return _apply(cloud_runner, tmp_path, {"fleet-1-a": {**on, "refresh": refresh}}, **kw).calls.count(build)

    assert sync("", boot=True) == 0 and sync("") == 0
    assert sync("2026-12-26T10:00:00Z", idle=False) == 1       # busy or not: a build disturbs no turn
    assert sync("2026-12-26T10:00:00Z") == 0
    assert sync("2026-12-26T11:00:00Z") == 1
    # A box with no shared toolchain has nothing for root to build.
    (tmp_path / "off").mkdir()
    off = _apply(cloud_runner, tmp_path / "off", {"fleet-1-a": {"features": {}, "refresh": "2026-12-26T11:00:00Z"}})
    assert build not in off.calls


def test_a_refresh_systemd_did_not_take_is_tried_again(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    monkeypatch.setattr(cloud_runner, "install_shared_env", lambda box, run=None: None)
    monkeypatch.setattr(cloud_runner, "install_turn_broker", lambda box, run=None: None)
    server = {"fleet-1-a": {"features": {"shared_env": True}, "refresh": "t1"}}
    tries = []

    def run(argv, **kw):
        if argv[-1] == "canopy-shared-env.service":
            tries.append(1)
            return subprocess.CompletedProcess(argv, 5 if len(tries) == 1 else 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    for _ in range(3):
        cloud_runner.apply_egress(BOX, RUNNERS, boot=False, run=run, chown=lambda *a: None, etc=tmp_path,
                                  systemd=tmp_path, fetch=lambda: server, idle=lambda u: True,
                                  hand_off=lambda u: 0, kill=lambda *a: None, broker_stale=lambda: False,
                                  shared_stale=lambda: False, aws_stale=lambda: False)
    assert len(tries) == 2


def test_the_egress_answer_carries_the_features(cloud_runner):
    body = {"runners": [{"name": "fleet-1-a", "locked": False, "allow": [], "features": ON},
                        {"name": "fleet-1-a-marshellis", "locked": False, "allow": [], "features": "junk"}]}
    got = cloud_runner.fetch_box_egress("https://x", post=lambda url, data: (200, body), proof=lambda u: "p")
    assert got["fleet-1-a"]["features"] == ON and got["fleet-1-a-marshellis"]["features"] is None
    assert got["fleet-1-a"]["refresh"] == ""
    body["runners"][0]["refresh_requested_at"] = "2026-12-26T10:00:00Z"
    got = cloud_runner.fetch_box_egress("https://x", post=lambda url, data: (200, body), proof=lambda u: "p")
    assert got["fleet-1-a"]["refresh"] == "2026-12-26T10:00:00Z"


# ── applying them ─────────────────────────────────────────────────────────────

def test_switched_on_it_waits_for_an_idle_runner_then_restarts_only_it(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    _apply(cloud_runner, tmp_path, {}, boot=True)
    assert "RUNNER_TURN_USERS" not in _env(tmp_path, "dimagi")
    busy = _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, idle=False)
    assert not any("canopy-runner@" in " ".join(c) for c in busy.calls)            # a turn is running: not yet
    assert "RUNNER_TURN_USERS" not in _env(tmp_path, "dimagi")
    run = _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}})
    env = _env(tmp_path, "dimagi")
    assert env["RUNNER_TURN_USERS"] == "1"
    assert env["PATH"].startswith(f"{cloud_runner.SHARED_ENV_PREFIX}/current/tools:")
    assert "RUNNER_TURN_USERS" not in _env(tmp_path, "marshellis")
    assert ["systemctl", "restart", "--no-block", "canopy-runner@dimagi.service"] in run.calls
    assert ["systemctl", "restart", "--no-block", "canopy-runner@marshellis.service"] not in run.calls
    # The box checks itself once turn users are on anywhere on it.
    assert ["systemctl", "start", "--no-block", "canopy-turn-self-check.service"] in run.calls


def test_a_busy_runner_that_can_hand_off_takes_a_feature_at_once(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    _apply(cloud_runner, tmp_path, {}, boot=True)
    signalled: list = []
    run = _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, idle=False, hands_off=4242,
                 signalled=signalled)
    assert _env(tmp_path, "dimagi")["RUNNER_TURN_USERS"] == "1"            # rewritten before the signal
    assert signalled == [(4242, cloud_runner.signal.SIGHUP)]               # a handoff: its turns run on
    assert not any("canopy-runner@" in " ".join(c) for c in run.calls)      # never a restart of a busy one
    assert ["systemctl", "start", "--no-block", "canopy-turn-self-check.service"] in run.calls
    again: list = []
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, idle=False, hands_off=4242, signalled=again)
    assert again == []                                                     # applied: not handed off again


def test_a_lock_change_on_a_busy_runner_still_waits_even_if_it_could_hand_off(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    _apply(cloud_runner, tmp_path, {}, boot=True)
    signalled: list = []
    locked = {"fleet-1-a": {"locked": True, "allow": [], "features": ON}}
    _apply(cloud_runner, tmp_path, locked, idle=False, hands_off=4242, signalled=signalled)
    assert signalled == [] and "RUNNER_TURN_USERS" not in _env(tmp_path, "dimagi")


def test_hands_off_reads_the_markers_update_runner_reads(cloud_runner, tmp_path):
    home = tmp_path / "home"
    state = home / ".canopy-runner"
    state.mkdir(parents=True)
    proc = tmp_path / "proc"
    (proc / "77").mkdir(parents=True)
    (proc / "77" / "cmdline").write_bytes(b"/usr/bin/python3\x00/opt/canopy-runner/cloud_runner.py\x00")
    runner = {"id": "dimagi", "home": str(home)}

    def now():
        return 1000.0

    def mark(**kw):
        (state / "in-flight").write_text(json.dumps({"count": 2, "at": 990.0, "handoff": 1, "pinned": 0, **kw}))

    (state / "supervisor.json").write_text(json.dumps({"pid": 77, "handoff": 1}))
    mark()
    assert cloud_runner.runner_hands_off(runner, now=now, proc=proc) == 77
    mark(pinned=1)                                       # a turn a handoff cannot carry
    assert cloud_runner.runner_hands_off(runner, now=now, proc=proc) == 0
    mark(at=100.0)                                       # a stale marker: unknown, wait
    assert cloud_runner.runner_hands_off(runner, now=now, proc=proc) == 0
    mark(handoff=0)                                      # a daemon that cannot hand off
    assert cloud_runner.runner_hands_off(runner, now=now, proc=proc) == 0
    mark()
    (proc / "77" / "cmdline").write_bytes(b"/usr/bin/sleep\x00")   # a reused pid
    assert cloud_runner.runner_hands_off(runner, now=now, proc=proc) == 0


def test_the_box_wide_pieces_are_installed_when_a_feature_needs_them(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    seen = []
    monkeypatch.setattr(cloud_runner, "install_shared_env",
                        lambda box, run=None: seen.append(("se", box.get("RUNNER_SHARED_ENV"))))
    monkeypatch.setattr(cloud_runner, "install_turn_broker",
                        lambda box, run=None: seen.append(("tb", box.get("RUNNER_TURN_USERS"))))
    _apply(cloud_runner, tmp_path, {}, boot=True)
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}})
    assert ("se", "1") in seen and ("tb", "1") in seen
    seen.clear()
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}})
    assert seen == []                                                         # unchanged: not again
    # New code reached the box by handoff, root's setup still owed: the broker follows it.
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, stale=True)
    assert seen == [("tb", "1")]
    seen.clear()
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, shared_stale=True)
    assert seen == [("se", "1")]                                              # and so does the toolchain
    seen.clear()
    off = {"fleet-1-a": {"features": {}}}
    _apply(cloud_runner, tmp_path, off, stale=True)                          # no turn users: left alone
    _apply(cloud_runner, tmp_path, off, stale=True)
    assert ("tb", "1") not in seen


def test_an_old_aws_broker_is_replaced_on_a_busy_box_even_with_no_features(cloud_runner, monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(cloud_runner, "install_aws_broker", lambda **kw: ran.append(1))
    server = {"fleet-1-a": {"locked": False, "allow": [], "features": {}}}
    _apply(cloud_runner, tmp_path, server, boot=True, aws_stale=True)
    assert ran == []                                # root's setup installs it at boot
    _apply(cloud_runner, tmp_path, server, idle=False)
    assert ran == []
    _apply(cloud_runner, tmp_path, server, idle=False, aws_stale=True)
    assert ran == [1]


def test_aws_broker_stale_reads_the_code_the_running_unit_was_started_from(cloud_runner, monkeypatch, tmp_path):
    """The unit `aws_broker.py --install` really writes is what this check reads."""
    import importlib.util
    import pathlib

    src = pathlib.Path(cloud_runner.__file__).resolve().parent
    monkeypatch.setattr(cloud_runner, "SYSTEMD_DIR", tmp_path)
    monkeypatch.setattr(cloud_runner, "_broker_refs", lambda run: ["ref"])
    out = {"now": lambda n: (src / n).read_text()}
    monkeypatch.setattr(cloud_runner, "_git_root", lambda _show, what, run=None: subprocess.CompletedProcess(
        [], 0, out["now"](what.rsplit("/", 1)[-1]), ""))
    assert cloud_runner.aws_broker_stale() is False                     # not installed: not ours to say
    spec = importlib.util.spec_from_file_location("aws_broker_for_stale", src / "aws_broker.py")
    ab = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ab)
    unit = tmp_path / "canopy-aws-broker.service"
    ab.install(run=lambda *a, **k: None, unit_path=unit)
    assert cloud_runner.aws_broker_stale() is False
    unit.write_text(unit.read_text().split("\n", 1)[1])                 # a unit from before it named its code
    assert cloud_runner.aws_broker_stale() is True
    ab.install(run=lambda *a, **k: None, unit_path=unit)
    out["now"] = lambda n: (src / n).read_text() + "# newer\n"
    assert cloud_runner.aws_broker_stale() is True
    out["now"] = lambda n: ""
    assert cloud_runner.aws_broker_stale() is False                     # unreadable: leave it


@pytest.mark.parametrize("changed", ["turn_broker.py", "broker_base.py", "turn_folders.py", "agent_git.py"])
def test_turn_broker_stale_covers_every_file_it_is_made_of(cloud_runner, tb, monkeypatch, tmp_path, changed):
    """The unit `turn_broker.py --install` really writes is what this reads: a helper that changed
    alone left the old one running."""
    src = pathlib.Path(cloud_runner.__file__).resolve().parent
    monkeypatch.setattr(cloud_runner, "SYSTEMD_DIR", tmp_path)
    monkeypatch.setattr(cloud_runner, "_broker_refs", lambda run: ["abc"])
    newer: set = set()
    monkeypatch.setattr(cloud_runner, "_git_root", lambda _show, what, run=None: subprocess.CompletedProcess(
        [], 0, (src / what.rsplit("/", 1)[-1]).read_text()
        + ("# newer\n" if what.rsplit("/", 1)[-1] in newer else ""), ""))
    assert tuple(cloud_runner._turn_broker_files(None)) == tb.BUNDLE
    assert cloud_runner.turn_broker_stale() is False                         # not installed: not ours to say
    monkeypatch.setattr(tb, "ensure_acl_tools", lambda **kw: True)
    tb.install(run=lambda *a, **k: None, unit_path=tmp_path / "canopy-turn-broker.service")
    assert cloud_runner.turn_broker_stale() is False
    newer.add(changed)
    assert cloud_runner.turn_broker_stale() is True
    monkeypatch.setattr(cloud_runner, "_git_root", lambda *a, run=None: subprocess.CompletedProcess(a, 128, "", "x"))
    assert cloud_runner.turn_broker_stale() is False                         # unreadable: leave it


def test_switched_off_the_runner_goes_back(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, boot=True)
    assert _env(tmp_path, "dimagi")["RUNNER_TURN_USERS"] == "1"
    run = _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": {}}})
    assert "RUNNER_TURN_USERS" not in _env(tmp_path, "dimagi")
    assert ["systemctl", "restart", "--no-block", "canopy-runner@dimagi.service"] in run.calls


@pytest.mark.parametrize("said", [None, {}, {"fleet-1-a": {"locked": False, "allow": [], "features": None}}],
                         ids=["unreachable", "without-this-runner", "without-features"])
@pytest.mark.parametrize("boot", [True, False])
def test_with_nothing_said_a_runner_keeps_what_it_had(cloud_runner, monkeypatch, tmp_path, said, boot):
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    _apply(cloud_runner, tmp_path, {"fleet-1-a": {"features": ON}}, boot=True)
    run = _apply(cloud_runner, tmp_path, said, boot=boot)
    env = _env(tmp_path, "dimagi")
    assert env["RUNNER_TURN_USERS"] == "1" and cloud_runner.SETTINGS_UNREAD_FLAG not in env
    assert not any("canopy-runner@dimagi" in " ".join(c) for c in run.calls)


def test_never_read_is_not_switched_off(cloud_runner, monkeypatch, tmp_path):
    """Turn users stay on where this runner's agents have users; a box that never had them runs, and says so."""
    monkeypatch.setattr(cloud_runner.shutil, "which", lambda t: None)
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path / "turns"))
    (tmp_path / "turns" / "dimagi" / "home" / "ada").mkdir(parents=True)
    unread = cloud_runner.SETTINGS_UNREAD_FLAG
    for boot in (True, False):
        _apply(cloud_runner, tmp_path, None, boot=boot)
        assert _env(tmp_path, "dimagi")["RUNNER_TURN_USERS"] == "1" and _env(tmp_path, "dimagi")[unread] == "1"
        assert "RUNNER_TURN_USERS" not in _env(tmp_path, "marshellis") and _env(tmp_path, "marshellis")[unread] == "1"
    _apply(cloud_runner, tmp_path, {r["name"]: {"features": {}} for r in RUNNERS})      # read: off means off
    for rid in ("dimagi", "marshellis"):
        assert not {"RUNNER_TURN_USERS", unread} & set(_env(tmp_path, rid))


def test_the_boxs_own_word_and_sensitive_data_stand_when_nothing_was_read(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "_had_turn_users", lambda r: True)
    assert cloud_runner.feature_env_for({**BOX, "RUNNER_TURN_USERS": "0"}, RUNNERS[0], None, None)[
        "RUNNER_TURN_USERS"] == "0"
    sensitive = {**BOX, "RUNNER_DATA_MODE": "sensitive_data"}
    assert cloud_runner.feature_env_for(sensitive, RUNNERS[0], None, {"RUNNER_TURN_USERS": "1"}) == {
        "RUNNER_SHARED_ENV": "1", "RUNNER_TURN_USERS": ""}


# ── what the runner reports ───────────────────────────────────────────────────

def test_the_runner_reports_the_boxs_self_check(cloud_runner, monkeypatch, tmp_path):
    checks = {}
    monkeypatch.setattr(cloud_runner, "_set_check", lambda n, s, d="": checks.__setitem__(n, (s, d)))
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    monkeypatch.setattr(cloud_runner, "RUNNER_INSTANCE", "dimagi")
    monkeypatch.setattr(cloud_runner, "TURN_SELF_CHECK_DIR", tmp_path)
    monkeypatch.setattr(cloud_runner, "SHARED_ENV_PREFIX", tmp_path / "shared")
    monkeypatch.setenv("RUNNER_SHARED_ENV", "1")
    cloud_runner._box_feature_checks()
    assert checks["turn_users"][0] == "warn" and checks["shared_env"][0] == "warn"
    (tmp_path / "dimagi.json").write_text(json.dumps({"at": 0, "ok": False, "passed": 14,
                                                      "failed": ["cannot see /etc/canopy-runner"]}))
    (tmp_path / "shared").mkdir()
    status = {"ok": True, "current": "g1", "browsers": ["1.59.1"], "at": time.time() - 7 * 3600}
    (tmp_path / "shared" / "status.json").write_text(json.dumps(status))
    cloud_runner._box_feature_checks()
    assert checks["shared_env"][0] == "warn" and "last checked for updates" in checks["shared_env"][1]
    (tmp_path / "shared" / "status.json").write_text(json.dumps({**status, "at": time.time()}))
    cloud_runner._box_feature_checks()
    assert checks["turn_users"][0] == "fail" and "14 passed, 1 failed" in checks["turn_users"][1]
    assert checks["shared_env"] == ("ok", "current g1; browsers 1.59.1")


def test_an_old_self_check_and_unread_settings_are_warnings(cloud_runner, monkeypatch, tmp_path):
    checks = {}
    monkeypatch.setattr(cloud_runner, "_set_check", lambda n, s, d="": checks.__setitem__(n, (s, d)))
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    monkeypatch.setattr(cloud_runner, "RUNNER_INSTANCE", "dimagi")
    monkeypatch.setattr(cloud_runner, "TURN_SELF_CHECK_DIR", tmp_path)
    monkeypatch.setattr(cloud_runner, "TURN_USER_RECORD", cloud_runner.TurnUserRecord(tmp_path / "record.json"))
    overdue = cloud_runner.TURN_CHECK_OVERDUE_SECONDS
    assert overdue > turn_self_check.SELF_CHECK_EVERY
    for age, ok, state in ((60, True, "ok"), (overdue + 60, True, "warn"), (overdue + 60, False, "fail")):
        (tmp_path / "dimagi.json").write_text(json.dumps({"at": time.time() - age, "ok": ok, "passed": 14}))
        cloud_runner._box_feature_checks()
        assert checks["turn_users"][0] == state, checks
    checks.clear()
    monkeypatch.setattr(cloud_runner, "TURN_USERS", False)
    cloud_runner._box_feature_checks()
    assert "turn_users" not in checks                                # switched off: nothing to say
    monkeypatch.setenv(cloud_runner.SETTINGS_UNREAD_FLAG, "1")
    cloud_runner._box_feature_checks()
    assert checks["turn_users"][0] == "warn"


def test_a_runner_on_the_shared_toolchain_reports_it_from_the_env_it_is_given(cloud_runner, monkeypatch, tmp_path):
    """`runner_env` gives a runner CANOPY_SHARED_TOOLS, not RUNNER_SHARED_ENV: keyed on the latter
    alone, `shared_env` never reported on a runner that ran on the toolchain."""
    env = cloud_runner.runner_env(RUNNERS[0], RUNNERS, {**BOX, "RUNNER_SHARED_ENV": "1"}, uid=1001, locked=False)
    assert env.get("CANOPY_SHARED_TOOLS") and "RUNNER_SHARED_ENV" not in env
    checks = {}
    monkeypatch.setattr(cloud_runner, "_set_check", lambda n, s, d="": checks.__setitem__(n, (s, d)))
    monkeypatch.setattr(cloud_runner, "TURN_USERS", False)
    monkeypatch.setattr(cloud_runner, "SHARED_ENV_PREFIX", tmp_path / "shared")
    monkeypatch.delenv("RUNNER_SHARED_ENV", raising=False)
    monkeypatch.setenv("CANOPY_SHARED_TOOLS", env["CANOPY_SHARED_TOOLS"])
    cloud_runner._box_feature_checks()
    assert checks["shared_env"][0] == "warn"
    monkeypatch.delenv("CANOPY_SHARED_TOOLS")
    checks.clear()
    cloud_runner._box_feature_checks()
    assert "shared_env" not in checks


def test_the_probe_asks_whether_it_can_reach_the_kms_broker_not_whether_the_path_exists():
    """InaccessiblePaths= leaves a mode-000 directory at the hidden path: it exists, and holds
    nothing a turn user can reach. Testing existence failed the self check on a sound box."""
    probe = turn_self_check._PROBE
    assert 'os.path.exists("/run/canopy-kms")' not in probe
    assert 'os.listdir("/run/canopy-kms")' in probe and "/run/canopy-kms/sock" in probe


def test_the_probe_lists_the_runners_own_files_in_canopy_state_not_that_the_folder_exists(monkeypatch, tmp_path):
    """A turn's own login is mounted in ~/.canopy, so the folder is there on a sound box."""
    import os

    state = tmp_path / ".canopy"
    for name in ("agent-token/turn/t.token", "device-key/key.pem", "own.json"):
        (state / name).parent.mkdir(parents=True, exist_ok=True)
        (state / name).write_text("x")
    start = turn_self_check._PROBE.index("state = os.path.join(runner_home")
    code = turn_self_check._PROBE[start:turn_self_check._PROBE.index('out["sees_other_agent"]')]

    def seen():
        out = {}
        exec(code, {"os": os, "out": out, "runner_home": str(tmp_path)})
        return out["runner_state"]

    assert seen() == ["device-key/key.pem"]
    me = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: me + 1)   # nothing here is the turn user's own now
    assert seen() == ["agent-token/turn/t.token", "device-key/key.pem", "own.json"]


# ── the box checks itself ─────────────────────────────────────────────────────

@pytest.fixture
def tb():
    spec = importlib.util.spec_from_file_location("turn_broker", EC2 / "turn_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_self_check_runs_when_due_and_reports(monkeypatch, tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "dimagi.env").write_text("RUNNER_TURN_USERS=1\n")
    (etc / "marshellis.env").write_text("RUNNER_SHARED_ENV=1\n")
    monkeypatch.setattr(turn_self_check, "RUNNER_ETC", etc)
    monkeypatch.setattr(turn_self_check, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(turn_self_check, "load_runners",
                        lambda path=None: {1001: {"id": "dimagi"}, 1002: {"id": "marshellis"}})
    ran = []

    def check(rid):
        ran.append(rid)
        print("PASS  runs as its own user")
        print("FAIL  cannot see /etc/canopy-runner")
        return 1
    reaped = []
    assert turn_self_check.self_check_due(now=1000.0, check=check, reap=lambda root, r: reaped.append(r["id"])) == 1
    assert ran == ["dimagi"]                             # only where it is on
    assert reaped == ["dimagi", "marshellis"]            # the sweep runs for every runner
    rep = json.loads((tmp_path / "reports" / "dimagi.json").read_text())
    assert rep["ok"] is False and rep["passed"] == 1 and rep["failed"] == ["cannot see /etc/canopy-runner"]
    assert (os.stat(tmp_path / "reports" / "dimagi.json").st_mode & 0o777) == 0o644
    # Not due again within the retry window; due after it.
    assert turn_self_check.self_check_due(now=1000.0 + 60, check=check) == 0
    assert turn_self_check.self_check_due(now=1000.0 + turn_self_check.SELF_CHECK_RETRY + 1, check=check) == 1
    # Something it tests changed (the runner's env): due at once.
    (etc / "dimagi.env").write_text("RUNNER_TURN_USERS=1\nRUNNER_SHARED_ENV=1\n")
    assert turn_self_check.self_check_due(now=1000.0 + turn_self_check.SELF_CHECK_RETRY + 2, check=check) == 1


def test_a_crashing_self_check_is_reported_as_a_failure(monkeypatch, tmp_path):
    (tmp_path / "dimagi.env").write_text("RUNNER_TURN_USERS=1\n")
    monkeypatch.setattr(turn_self_check, "RUNNER_ETC", tmp_path)
    monkeypatch.setattr(turn_self_check, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(turn_self_check, "load_runners", lambda path=None: {1001: {"id": "dimagi"}})

    def boom(rid):
        raise RuntimeError("no systemd")
    turn_self_check.self_check_due(now=5.0, check=boom)
    rep = json.loads((tmp_path / "reports" / "dimagi.json").read_text())
    assert rep["ok"] is False and "crashed" in rep["failed"][0]


def test_install_writes_the_self_check_unit(tb, tmp_path):
    ran = []
    tb.install(run=lambda argv, **kw: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
               unit_path=tmp_path / "canopy-turn-broker.service")
    assert "turn_self_check.py --due" in (tmp_path / "canopy-turn-self-check.service").read_text()
    assert ["systemctl", "daemon-reload"] in ran


T1 = "0f3c2a1e-1111-4222-8333-444455556661"
T2 = "0f3c2a1e-1111-4222-8333-444455556662"
T3 = "0f3c2a1e-1111-4222-8333-444455556663"


def test_root_stops_a_turn_user_attempt_no_turn_of_the_runners_is_behind(tb, tmp_path):
    """A runner that gave up on an attempt (or died) left its CLI running as the agent's own user:
    root's minute job stops it once the runner holds no state for that turn, and only then."""
    root, home = tmp_path / "turns-root", tmp_path / "home"
    runner = {"id": "dimagi", "home": str(home)}
    state = home / ".canopy-runner" / "turns"
    state.mkdir(parents=True)
    for t in (T1, T2, T3):
        (root / "dimagi" / "turns" / t / "attempt-1").mkdir(parents=True)
    (state / T2).mkdir()                                     # T2: the runner's turn, still running
    old = 1_000_000.0
    for t in (T1, T2):
        os.utime(root / "dimagi" / "turns" / t, (old, old))
    killed = []

    def run(argv, **kw):
        killed.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, "", "")
    now = old + turn_upkeep.ORPHAN_GRACE_SECONDS + 1
    os.utime(root / "dimagi" / "turns" / T3, (now - 60, now - 60))   # T3: just started
    assert turn_upkeep.reap_orphans(root, runner, now=now, run=run) == [T1]
    assert killed == [tb.unit_name(T1, 1)]
    assert not (root / "dimagi" / "turns" / T1).exists()
    assert (root / "dimagi" / "turns" / T2).exists() and (root / "dimagi" / "turns" / T3).exists()


def test_the_sweep_does_nothing_for_a_runner_without_turn_state(tmp_path):
    root = tmp_path / "turns-root"
    (root / "dimagi" / "turns" / T1).mkdir(parents=True)
    os.utime(root / "dimagi" / "turns" / T1, (1.0, 1.0))
    assert turn_upkeep.reap_orphans(root, {"id": "dimagi", "home": str(tmp_path / "nohome")}, now=10.0**7,
                           run=lambda *a, **k: pytest.fail("killed with nothing to compare against")) == []
    assert (root / "dimagi" / "turns" / T1).exists()
