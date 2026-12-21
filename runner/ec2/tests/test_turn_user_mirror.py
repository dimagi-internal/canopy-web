"""A turn run as its agent's own user, in its agent's own folders (turn_broker.py's mirror).

The agent's clone, session worktree, transcripts and gog home are adopted (moved to root's side,
a symlink left where they were), and the turn's unit sees them at the runner's paths. Its own
files (secrets, caller, MCP config) are copied in; nothing else of the runner's is visible. A
locked runner's turn users reach only its proxy. Everything refused runs the turn as before."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

import pytest

EC2 = pathlib.Path(__file__).resolve().parent.parent
T = "0f3c2a1e-1111-4222-8333-444455556666"


@pytest.fixture
def tb():
    spec = importlib.util.spec_from_file_location("turn_broker", EC2 / "turn_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _runner(tmp_path) -> dict:
    home = tmp_path / "home" / "cu-dimagi"
    home.mkdir(parents=True)
    return {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}


def _no_acl(path, turn_user_name, runner_user, run=None):
    return None


def _as_me(argv, **kw):
    return subprocess.run(argv, capture_output=True, text=True)


# ── adopting an agent's folders ──────────────────────────────────────────────

def test_adopt_moves_the_folder_and_leaves_a_link_the_runner_keeps_using(tb, tmp_path):
    r = _runner(tmp_path)
    clone = pathlib.Path(r["home"]) / "agents" / "ada"
    clone.mkdir(parents=True)
    (clone / "README").write_text("ada")
    dest = tb.adopt(tmp_path / "turns", r, "ada", "agent", grant=_no_acl)
    assert dest == tb.adopted_path(tmp_path / "turns", "dimagi", "ada", "agent")
    assert clone.is_symlink() and os.readlink(clone) == str(dest)
    assert (clone / "README").read_text() == "ada"            # the runner's path still works
    # Every folder on the way to it is root's side, not the runner's home.
    assert not str(dest).startswith(r["home"])
    # Again: nothing moves.
    assert tb.adopt(tmp_path / "turns", r, "ada", "agent", grant=_no_acl) == dest


def test_a_missing_folder_is_made_on_roots_side(tb, tmp_path):
    r = _runner(tmp_path)
    dest = tb.adopt(tmp_path / "turns", r, "ada", "session", "s-1", grant=_no_acl)
    link = pathlib.Path(r["home"]) / "work" / "sessions" / "s-1"
    assert dest.is_dir() and os.readlink(link) == str(dest)


def test_a_link_the_broker_did_not_make_is_refused(tb, tmp_path):
    r = _runner(tmp_path)
    other = tmp_path / "another-tree" / "agents" / "ada"
    other.mkdir(parents=True)
    (pathlib.Path(r["home"]) / "agents").mkdir()
    (pathlib.Path(r["home"]) / "agents" / "ada").symlink_to(other)
    with pytest.raises(tb.Refused, match="link"):
        tb.adopt(tmp_path / "turns", r, "ada", "agent", grant=_no_acl)
    assert other.is_dir()                                     # never moved


def test_a_symlinked_parent_is_never_followed(tb, tmp_path):
    r = _runner(tmp_path)
    other = tmp_path / "another-tree" / "agents"
    (other / "ada").mkdir(parents=True)
    (pathlib.Path(r["home"]) / "agents").symlink_to(other)
    with pytest.raises(tb.Refused, match="plain folder"):
        tb.adopt(tmp_path / "turns", r, "ada", "agent", grant=_no_acl)
    assert (other / "ada").is_dir()


@pytest.mark.parametrize("kind,name", [("agent", "x"), ("session", "../etc"), ("session", ""),
                                       ("transcripts", "no-leading-dash"), ("home", "")])
def test_only_known_folders_with_valid_names_are_adopted(tb, tmp_path, kind, name):
    with pytest.raises(tb.Refused):
        tb.adopt(tmp_path / "turns", _runner(tmp_path), "ada", kind, name, grant=_no_acl)


def test_release_puts_everything_back(tb, tmp_path):
    r = _runner(tmp_path)
    clone = pathlib.Path(r["home"]) / "agents" / "ada"
    clone.mkdir(parents=True)
    (clone / "f").write_text("x")
    tb.adopt(tmp_path / "turns", r, "ada", "agent", grant=_no_acl)
    tb.adopt(tmp_path / "turns", r, "ada", "session", "s-1", grant=_no_acl)
    moved = tb.release(tmp_path / "turns", r, "ada")
    assert sorted(moved) == ["agent:ada", "session:s-1"]
    assert clone.is_dir() and not clone.is_symlink() and (clone / "f").read_text() == "x"


def test_orphaned_sessions_go_after_their_grace(tb, tmp_path):
    r = _runner(tmp_path)
    dest = tb.adopt(tmp_path / "turns", r, "ada", "session", "s-1", grant=_no_acl)
    (pathlib.Path(r["home"]) / "work" / "sessions" / "s-1").unlink()   # the runner's sweep
    assert tb.gc_orphans(tmp_path / "turns", r) == []                   # within the grace
    assert tb.gc_orphans(tmp_path / "turns", r, now=dest.stat().st_mtime + tb.ORPHAN_GRACE_SECONDS + 1) == \
        ["ada/session/s-1"]
    assert not dest.exists()


# ── the mirror a turn sees ───────────────────────────────────────────────────

def _adopted(tb, tmp_path):
    r = _runner(tmp_path)
    home = pathlib.Path(r["home"])
    (home / "agents" / "ada").mkdir(parents=True)
    root = tmp_path / "turns"
    tb.adopt(root, r, "ada", "agent", grant=_no_acl)
    tb.adopt(root, r, "ada", "session", "s-1", grant=_no_acl)
    tb.adopt(root, r, "ada", "session", "s-2", grant=_no_acl)
    cwd = str(home / "work" / "sessions" / "s-1")
    tb.adopt(root, r, "ada", "transcripts", tb.encode_project_dir(cwd), grant=_no_acl)
    return root, r, home, cwd


def test_a_turn_sees_its_clone_and_its_own_session_only(tb, tmp_path):
    root, r, home, cwd = _adopted(tb, tmp_path)
    binds, dests = tb.mirror_binds(root, r, "ada", cwd)
    assert dests == [str(home / "agents" / "ada"), cwd, str(home / ".claude" / "projects" / tb.encode_project_dir(cwd))]
    assert all(src.startswith(str(root)) for src, _d in binds)
    assert str(home / "work" / "sessions" / "s-2") not in dests     # another session of the agent's


def test_a_cwd_outside_its_agents_adopted_folders_is_refused(tb, tmp_path):
    root, r, home, _cwd = _adopted(tb, tmp_path)
    (home / "elsewhere").mkdir()
    for cwd in (str(home / "elsewhere"), str(tmp_path)):
        with pytest.raises(tb.Refused, match="its own agent"):
            tb.mirror_binds(root, r, "ada", cwd)
    # Another agent's turn cannot name ada's folders.
    with pytest.raises(tb.Refused):
        tb.mirror_binds(root, r, "eva", str(home / "agents" / "ada"))


def test_the_mirror_unit_mounts_its_home_folders_and_hides_run_canopy(tb):
    argv = tb.relay_argv("u", "ct-dimagi-ada", pathlib.Path("/var/lib/canopy-turns/dimagi/home/ada"),
                         pathlib.Path("/a"), [("/f", "/home/cu-dimagi/.claude/plugins/cache")],
                         [("/var/lib/canopy-turns/dimagi/home/ada", "/home/cu-dimagi"),
                          ("/var/lib/canopy-turns/dimagi/agents/ada/agent/_", "/home/cu-dimagi/agents/ada")],
                         "/home/cu-dimagi")
    props = [a.split("=", 1)[1] for a in argv if a.startswith("--property=")]
    assert "TemporaryFileSystem=/run/canopy" in props and "ProtectHome=tmpfs" in props
    assert ("BindPaths=/var/lib/canopy-turns/dimagi/home/ada:/home/cu-dimagi "
            "/var/lib/canopy-turns/dimagi/agents/ada/agent/_:/home/cu-dimagi/agents/ada") in props
    assert "--setenv=HOME=/home/cu-dimagi" in argv
    rw = next(p for p in props if p.startswith("ReadWritePaths="))
    assert "-/home/cu-dimagi/agents/ada" in rw


def test_git_is_told_the_runners_clone_is_safe(tb):
    assert tb.git_safe_env({}) == {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                                   "GIT_CONFIG_VALUE_0": "*"}
    got = tb.git_safe_env({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_1": "credential.helper"})
    assert got["GIT_CONFIG_COUNT"] == "3" and got["GIT_CONFIG_KEY_2"] == "safe.directory"
    assert got["GIT_CONFIG_KEY_1"] == "credential.helper"


# ── the turn's own files ─────────────────────────────────────────────────────

def test_only_the_turns_named_files_are_copied_in(tb):
    env = {"CANOPY_AGENT_ENV_FILE": "/run/canopy/1001/t.env", "CANOPY_CALLER": "/home/cu-dimagi/.canopy/caller/t.json",
           "RUNNER_TOKEN_FILE": "/home/cu-dimagi/.canopy-runner/runner-token.json",
           "CANOPY_GOG_SECRET_FILE": "/etc/canopy-runner/dimagi.gog-secret"}
    paths = tb.turn_file_paths(env, ["claude", "-p", "--mcp-config", "/home/cu-dimagi/.canopy/mcp/t.json"])
    assert paths == ["/run/canopy/1001/t.env", "/home/cu-dimagi/.canopy/caller/t.json",
                     "/home/cu-dimagi/.canopy/mcp/t.json"]


def test_a_turn_file_is_copied_as_the_runner_and_handed_to_the_turn(tb, tmp_path):
    r = _runner(tmp_path)
    caller = pathlib.Path(r["home"]) / ".canopy" / "caller" / "t.json"
    caller.parent.mkdir(parents=True)
    caller.write_text('{"who": "x"}')
    attempt = tmp_path / "attempt"
    attempt.mkdir()
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw.get("user")))
        if argv[0] == "setfacl":
            return subprocess.CompletedProcess(argv, 0, "", "")
        return _as_me(argv)
    [(src, dest)] = tb.snapshot_files([str(caller)], r, attempt, os.getuid(), os.getgid(), run=run)
    assert dest == str(caller) and pathlib.Path(src).read_text() == '{"who": "x"}'
    assert (pathlib.Path(src).stat().st_mode & 0o777) == 0o400
    assert any(a[0] == "cp" and u == r["uid"] for a, u in calls)       # copied AS the runner


def test_a_file_outside_the_runners_own_places_is_refused(tb, tmp_path):
    r = _runner(tmp_path)
    (tmp_path / "attempt").mkdir()
    with pytest.raises(tb.Refused, match="runner's own"):
        tb.snapshot_files(["/etc/shadow"], r, tmp_path / "attempt", os.getuid(), os.getgid(), run=_as_me)


# ── a locked runner's turn users ─────────────────────────────────────────────

def test_no_egress_record_counts_as_locked(tb, tmp_path):
    assert tb.runner_locked("dimagi", tmp_path / "none.json") is True
    state = tmp_path / "egress.state.json"
    state.write_text(json.dumps({"applied": {"dimagi": False, "marshellis": True}}))
    assert tb.runner_locked("dimagi", state) is False
    assert tb.runner_locked("marshellis", state) is True
    assert tb.runner_locked("new-one", state) is True


def test_a_locked_runners_turn_user_reaches_only_its_proxy(tb):
    assert tb.turn_egress_rules(64001, 1001, locked=False) == []
    rules = tb.turn_egress_rules(64001, 1001, locked=True)
    assert rules == [["-m", "owner", "--uid-owner", "64001", "-o", "lo", "-p", "tcp", "--dport",
                      str(tb.egress_port(1001)), "-j", "RETURN"],
                     ["-m", "owner", "--uid-owner", "64001", "-j", "REJECT"]]


def test_sync_turn_egress_puts_its_rules_in_its_own_chain(tb, monkeypatch):
    monkeypatch.setattr(tb.shutil, "which", lambda name: None)       # no ip6tables
    ran = []

    def run(argv, **kw):
        ran.append(argv)
        out = ""
        if argv[1:2] == ["-S"]:
            out = f"-N {tb.TURN_EGRESS_CHAIN}\n-A {tb.TURN_EGRESS_CHAIN} -m owner --uid-owner 64001 -j REJECT\n"
        return subprocess.CompletedProcess(argv, 0 if argv[1] != "-C" else 1, out, "")
    tb.sync_turn_egress(64001, 1001, True, run=run)
    assert ["iptables", "-I", "OUTPUT", "1", "-j", tb.TURN_EGRESS_CHAIN] in ran
    assert ["iptables", "-D", tb.TURN_EGRESS_CHAIN, "-m", "owner", "--uid-owner", "64001", "-j", "REJECT"] in ran
    adds = [a for a in ran if a[1] == "-A"]
    assert [a[3:] for a in adds] == tb.turn_egress_rules(64001, 1001, True)


def test_a_rule_that_wont_go_in_refuses_a_locked_turn(tb, monkeypatch):
    monkeypatch.setattr(tb.shutil, "which", lambda name: None)

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1 if argv[1] in ("-A", "-I", "-C") else 0, "", "")
    with pytest.raises(tb.Refused):
        tb.sync_turn_egress(64001, 1001, True, run=run)


# ── through the broker ───────────────────────────────────────────────────────

def test_a_mirror_spawn_mounts_the_agents_folders_and_its_files(tb, tmp_path):
    root, r, home, cwd = _adopted(tb, tmp_path)
    caller = home / ".canopy" / "caller" / "t.json"
    caller.parent.mkdir(parents=True)
    caller.write_text("{}")
    calls = []

    def run(argv, **kw):
        calls.append(list(argv))
        if argv[0] == "cp":
            return _as_me(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    me = os.getuid(), os.getgid()
    broker = tb.TurnBroker.__new__(tb.TurnBroker)
    broker.root, broker.run, broker._lock = root, run, __import__("threading").Lock()
    broker.ensure = lambda user, home, run: me
    broker.grant = lambda path, user, run: None
    broker.mkdir = lambda d, uid, gid, mode: (d.mkdir(parents=True, exist_ok=True), os.chmod(d, mode))
    broker.share = lambda *a, **k: []
    broker.overlay = tb.shared_overlay
    broker.egress = lambda *a, **k: None
    env = {"CANOPY_CALLER": str(caller), "PATH": "/usr/bin"}
    body = json.dumps(env).encode()
    reply = broker._op_spawn({"turn": T, "slug": "ada", "argv": ["claude", "-p"], "cwd": cwd, "stdin": True,
                              "size": len(body)}, body, r)
    assert reply["ok"]
    # The turn user's own, or Claude Code runs none of its plugins' hooks.
    assert (tb.turn_home(root, r["id"], "ada") / tb.PLUGIN_DATA_REL).is_dir()
    unit = next(c for c in calls if c[0] == "systemd-run")
    props = [a.split("=", 1)[1] for a in unit if a.startswith("--property=")]
    rw = next(p for p in props if p.startswith("BindPaths="))
    assert f":{home} " in rw and f":{home / 'agents' / 'ada'}" in rw and f":{cwd}" in rw
    ro = next(p for p in props if p.startswith("BindReadOnlyPaths="))
    assert f":{caller}" in ro
    written = json.loads((pathlib.Path(reply["attempt"]) / "env.json").read_text())
    assert written["HOME"] == str(home) and written["GIT_CONFIG_KEY_0"] == "safe.directory"


def test_a_turn_user_owns_its_plugin_data_folders(tb, tmp_path):
    """Claude Code skips a plugin's hooks when it can't make data/<plugin>: canopy's guards were off."""
    home = tmp_path / "home"
    data = home / ".claude" / "plugins" / "data"
    (data / "ace-ace").mkdir(parents=True)
    os.chmod(data, 0o555)              # as systemd leaves it: not the turn user's to write
    os.chmod(data / "ace-ace", 0o555)
    dests = [".claude/plugins/cache", ".claude/plugins/data/ace-ace/node-deps", ".claude/settings.json"]
    tb.own_plugin_data(home, dests, os.getuid(), os.getgid())
    for d in (data, data / "ace-ace"):
        assert d.stat().st_mode & 0o777 == 0o755 and d.stat().st_uid == os.getuid()
    (data / "canopy-canopy").mkdir()
    assert not (home / ".claude" / "plugins" / "cache").exists()   # only the data folders


@pytest.mark.parametrize("link", [".claude", ".claude/plugins/data"])
def test_plugin_data_never_follows_a_link_the_turn_left(tb, tmp_path, link):
    home, outside = tmp_path / "home", tmp_path / "outside"
    (home / link).parent.mkdir(parents=True)
    outside.mkdir(mode=0o700)
    (home / link).symlink_to(outside)
    tb.own_plugin_data(home, [], os.getuid(), os.getgid())
    assert not (home / link).is_symlink() and (home / tb.PLUGIN_DATA_REL).is_dir()
    assert list(outside.iterdir()) == [] and outside.stat().st_mode & 0o777 == 0o700


def test_a_spawn_with_a_runner_login_folder_is_refused(tb, tmp_path):
    root, r, home, cwd = _adopted(tb, tmp_path)
    broker = tb.TurnBroker.__new__(tb.TurnBroker)
    broker.root, broker._lock = root, __import__("threading").Lock()
    body = json.dumps({"CLAUDE_CONFIG_DIR": str(home / ".claude-logins" / "x")}).encode()
    with pytest.raises(tb.Refused, match="Claude login"):
        broker._op_spawn({"turn": T, "slug": "ada", "argv": ["claude"], "cwd": cwd, "stdin": False,
                          "size": len(body)}, body, r)


# ── the runner's half ────────────────────────────────────────────────────────

def test_only_listed_agents_run_as_their_own_users(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "TURN_USERS", False)
    assert not cloud_runner._turn_user_for("hal")
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    monkeypatch.setattr(cloud_runner, "TURN_USERS_AGENTS", frozenset())
    assert cloud_runner._turn_user_for("hal") and not cloud_runner._turn_user_for("")
    monkeypatch.setattr(cloud_runner, "TURN_USERS_AGENTS", frozenset({"hal"}))
    assert cloud_runner._turn_user_for("hal") and not cloud_runner._turn_user_for("eva")


def test_what_a_turn_adopts_follows_its_cwd(cloud_runner, tmp_path):
    home, work = tmp_path / "h", str(tmp_path / "h" / "work")
    got = cloud_runner.turn_user_adoptions("hal", home / "work" / "sessions" / "abc" / "sub",
                                           {"GOG_HOME": str(home / ".gog" / "hal")}, home=home, work_dir=work)
    assert [k for k, _n in got] == ["agent", "session", "transcripts", "gog"]
    assert got[1] == ("session", "abc")
    assert got[2] == ("transcripts", cloud_runner._encode_project_dir(home / "work" / "sessions" / "abc" / "sub"))
    assert [k for k, _n in cloud_runner.turn_user_adoptions("hal", home / "agents" / "hal", {}, home=home,
                                                            work_dir=work)] == ["agent", "transcripts"]
    with pytest.raises(OSError):
        cloud_runner.turn_user_adoptions("hal", home / "agents" / "eva", {}, home=home, work_dir=work)
    with pytest.raises(OSError):
        cloud_runner.turn_user_adoptions("hal", tmp_path / "elsewhere", {}, home=home, work_dir=work)


def test_a_confined_turn_is_never_handed_to_the_broker(cloud_runner, monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: asked.append(op))
    cloud_runner._TURN_ENV.relay_slug = "hal"
    try:
        with pytest.raises(OSError, match="confined"):
            cloud_runner._turn_user_attempt(T, ["claude"], tmp_path, {"CANOPY_PROFILE": "/x"}, False)
        with pytest.raises(OSError, match="confined"):
            cloud_runner._turn_user_attempt(T, ["claude", "--settings", "/s"], tmp_path, {}, False)
    finally:
        cloud_runner._TURN_ENV.relay_slug = ""
    assert asked == []


def test_a_refused_turn_user_spawn_is_relayed_as_the_runner(cloud_runner, monkeypatch, tmp_path):
    """Turning turn users on never costs a turn its relay: a refusal runs it exactly as with it off."""
    turn2 = "0f3c2a1e-1111-4222-8333-444455556667"
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    monkeypatch.setattr(cloud_runner, "TURN_USERS_AGENTS", frozenset())
    monkeypatch.setattr(cloud_runner, "TURN_STATE_ROOT", pathlib.Path(tempfile.mkdtemp(dir="/tmp")) / "turns")

    def refuse(op, body=b"", **fields):
        raise OSError("A turn runs inside a folder of its own agent's.")
    monkeypatch.setattr(cloud_runner, "_turn_broker", refuse)
    cloud_runner._TURN_ENV.relay_turn = turn2
    cloud_runner._TURN_ENV.relay_slug = "ada"
    try:
        proc, err = cloud_runner._spawn_cli(turn2, [sys.executable, "-c", "print('hi')"], tmp_path,
                                            dict(os.environ), tmp_path / "stderr.log")
        assert isinstance(proc, cloud_runner.RelayProc) and not proc.turn_user
        assert proc.wait(timeout=30) == 0
        if err:
            err.close()
    finally:
        cloud_runner._TURN_ENV.relay_turn = ""
        cloud_runner._TURN_ENV.relay_slug = ""


def test_the_box_turns_turn_users_on_per_runner(cloud_runner):
    [u] = cloud_runner.parse_runners("tree:dimagi", workspace="dimagi", box="b")
    box = {"RUNNER_NAME": "b", "RUNNER_WORKSPACE": "dimagi"}
    assert "RUNNER_TURN_USERS" not in cloud_runner.runner_env(u, [u], box, uid=2001)
    env = cloud_runner.runner_env(u, [u], {**box, "RUNNER_TURN_USERS": "1", "RUNNER_TURN_USERS_AGENTS": "hal"},
                                  uid=2001)
    assert env["RUNNER_TURN_USERS"] == "1" and env["RUNNER_TURN_USERS_AGENTS"] == "hal"


def test_the_self_check_fails_plainly_for_a_runner_it_does_not_know(tb, monkeypatch, capsys):
    monkeypatch.setattr(tb, "load_runners", lambda path=None: {})
    assert tb.self_check("nobody") == 1
    assert "FAIL  no runner 'nobody'" in capsys.readouterr().out


def test_install_puts_setfacl_on_a_box_without_it(tb):
    ran = []

    def run(argv, **kw):
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert tb.ensure_acl_tools(run=run, which=lambda name: None) is True
    assert ran == [["apt-get", "install", "-y", "-qq", "acl"]]
    ran.clear()
    assert tb.ensure_acl_tools(run=run, which=lambda name: "/usr/bin/setfacl") is True and ran == []


def test_a_turn_users_relay_leaves_its_state_readable_by_the_runner(cloud_runner, tmp_path):
    """The daemon (the runner's user) reads host.json to see the CLI start and exit.json to see it
    end, through the folder's ACL. A 0600 file masks that ACL: every real turn waited out its start
    and ran as the runner, while root's self check (which reads anything) still passed."""
    attempt = pathlib.Path(tempfile.mkdtemp(prefix="tu-", dir="/tmp")) / "attempt-1"
    attempt.mkdir()
    (attempt / "spawn.json").write_text(json.dumps(
        {"argv": [sys.executable, "-c", "import sys; print('echo:' + sys.stdin.readline().strip())"],
         "cwd": str(tmp_path), "stdin": True, "turn_user": True}))
    (attempt / "env.json").write_text(json.dumps({"PATH": os.environ.get("PATH", "/usr/bin:/bin")}))
    host = subprocess.Popen([sys.executable, str(EC2 / "cloud_runner.py"), "--turn-host", str(attempt)])
    try:
        deadline = time.monotonic() + 20
        while not (attempt / "in.sock").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (attempt / "host.json").stat().st_mode & 0o777 == 0o660
        import socket  # noqa: PLC0415
        s = socket.socket(socket.AF_UNIX)
        s.connect(str(attempt / "in.sock"))
        s.sendall(b"ping\n\x00close\n")
        s.close()
        assert host.wait(timeout=20) == 0
    finally:
        if host.poll() is None:
            host.kill()
    assert (attempt / "exit.json").stat().st_mode & 0o777 == 0o660
    assert "o\techo:ping" in (attempt / "wire.log").read_text()
    assert not (attempt / "env.json").exists()


def test_a_turn_user_relay_that_never_starts_is_stopped_and_relayed_as_the_runner(cloud_runner, monkeypatch, tmp_path):
    """The broker started the attempt but the runner never saw its CLI start: the attempt is
    cleared (so no copy of the turn lives on as the agent's own user) and the turn is relayed as the
    runner, still adoptable."""
    turn3 = "0f3c2a1e-1111-4222-8333-444455556668"
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    monkeypatch.setattr(cloud_runner, "TURN_USERS_AGENTS", frozenset())
    monkeypatch.setattr(cloud_runner, "RELAY_START_TIMEOUT", 0.5)
    monkeypatch.setattr(cloud_runner, "TURN_STATE_ROOT", pathlib.Path(tempfile.mkdtemp(dir="/tmp")) / "turns")
    silent = tmp_path / "broker-attempt"
    silent.mkdir()                                     # no host.json the runner can read, ever
    monkeypatch.setattr(cloud_runner, "_turn_user_attempt", lambda *a, **k: silent)
    asked = []
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or {"ok": True})
    cloud_runner._TURN_ENV.relay_turn = turn3
    cloud_runner._TURN_ENV.relay_slug = "hal"
    try:
        proc = cloud_runner.RelayProc.spawn(turn3, [sys.executable, "-c", "print('hi')"], cwd=tmp_path,
                                            env=dict(os.environ), stdin=False, executor="acp")
        assert isinstance(proc, cloud_runner.RelayProc) and not proc.turn_user
        assert proc.wait(timeout=30) == 0
    finally:
        cloud_runner._TURN_ENV.relay_turn = ""
        cloud_runner._TURN_ENV.relay_slug = ""
    assert asked == [("clear", {"turn": turn3})]
