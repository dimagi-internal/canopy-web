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
    moved = tb.release(tmp_path / "turns", r, "ada", run=lambda argv, **kw: _as_me(argv))
    assert sorted(moved) == ["agent:ada", "session:s-1"]
    assert clone.is_dir() and not clone.is_symlink() and (clone / "f").read_text() == "x"


def test_orphaned_sessions_go_after_their_grace(tb, tmp_path):
    r = _runner(tmp_path)
    dest = tb.adopt(tmp_path / "turns", r, "ada", "session", "s-1", grant=_no_acl)
    (pathlib.Path(r["home"]) / "work" / "sessions" / "s-1").unlink()   # the runner's sweep
    assert tb.gc_orphans(tmp_path / "turns", r) == []                   # within the grace
    assert tb.gc_orphans(tmp_path / "turns", r, now=dest.stat().st_mtime + tb.ADOPTED_GRACE_SECONDS + 1) == \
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


def test_a_per_turn_files_folder_is_mounted_so_no_empty_file_is_left_per_turn(tb):
    home = pathlib.Path("/home/cu")
    c = "/home/cu/.canopy"
    files = [("/a/files/0/e.env", "/run/canopy/1001/e.env"), ("/a/files/1/t.json", f"{c}/caller/t.json"),
             ("/a/files/2/t.json", f"{c}/mcp/ada/t.json"), ("/a/files/3/t.token", f"{c}/agent-token/turn/t.token"),
             ("/a/files/4/x.json", f"{c}/x.json"), ("/a/files/5/c.key", f"{c}/chat/chat/c.key")]
    assert tb.folder_mounts(files, home) == [
        files[0], ("/a/files/1", f"{c}/caller"), ("/a/files/2", f"{c}/mcp/ada"),
        ("/a/files/3", f"{c}/agent-token/turn"), files[4], ("/a/files/5", f"{c}/chat/chat")]
    two = [("/a/files/0/t.json", f"{c}/caller/t.json"), ("/a/files/1/u.json", f"{c}/caller/u.json")]
    assert tb.folder_mounts(two, home) == two       # one folder can't be mounted over the other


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
    # Its /tmp is the conversation's, and an adopted folder is written at its real path too.
    tmp = tb.agent_state(root, r["id"], "ada") / "tmp" / tb.encode_project_dir(cwd)
    assert f"{tmp / 'tmp'}:/tmp" in rw and f"{tmp / 'var-tmp'}:/var/tmp" in rw
    assert not any(a == "--property=PrivateTmp=yes" for a in unit)
    writable = next(p for p in props if p.startswith("ReadWritePaths="))
    assert f"-{tb.adopted_path(root, r['id'], 'ada', 'agent')}" in writable.split()
    ro = next(p for p in props if p.startswith("BindReadOnlyPaths="))
    assert f"/files/0:{caller.parent}" in ro.split("=", 1)[1]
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
    tb.own_mount_parents(home, dests, os.getuid(), os.getgid())
    for d in (data, data / "ace-ace"):
        assert d.stat().st_mode & 0o777 == 0o755 and d.stat().st_uid == os.getuid()
    (data / "canopy-canopy").mkdir()
    assert not (home / ".claude" / "plugins" / "cache").exists()   # the folders above a mount, not the mount


@pytest.mark.parametrize("link", [".claude", ".claude/plugins/data"])
def test_plugin_data_never_follows_a_link_the_turn_left(tb, tmp_path, link):
    home, outside = tmp_path / "home", tmp_path / "outside"
    (home / link).parent.mkdir(parents=True)
    outside.mkdir(mode=0o700)
    (home / link).symlink_to(outside)
    tb.own_mount_parents(home, [], os.getuid(), os.getgid())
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


def test_a_turn_with_no_chat_runs_in_its_own_adopted_worktree(tb, tmp_path):
    root, r, home, _cwd = _adopted(tb, tmp_path)
    cwd = str(home / "work" / "agents" / "ada" / "0f3c2a1e")
    tb.adopt(root, r, "ada", "worktree", "0f3c2a1e", grant=_no_acl)
    _binds, dests = tb.mirror_binds(root, r, "ada", cwd)
    assert cwd in dests and str(home / "agents" / "ada") in dests


def test_only_the_agent_and_its_runner_pass_into_its_state(tb, tmp_path):
    """Adopted folders are 0755 more often than not: out of the runner's private home, any other
    agent's turn user could read them. One setfacl, so no turn running in it is shut out meanwhile."""
    calls = []
    tb.close_state(tmp_path, "ct-dimagi-ada", "cu-dimagi",
                   run=lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    assert calls == [["setfacl", "--set", "u::rwx,g::---,o::---,u:ct-dimagi-ada:r-x,u:cu-dimagi:r-x,m::r-x",
                      str(tmp_path)]]


def test_what_both_users_write_is_shared_again_at_every_adopt(tb, tmp_path):
    r, root, granted = _runner(tmp_path), tmp_path / "turns", []
    grant = lambda path, *_a: granted.append(path.parent.name)  # noqa: E731
    for _ in range(2):
        tb.adopt(root, r, "ada", "transcripts", "-x", grant=grant)
        tb.adopt(root, r, "ada", "session", "s-1", grant=grant)
    assert granted == ["transcripts", "session", "transcripts"]


def test_a_session_the_runner_made_again_is_adopted_beside_the_old_one(tb, tmp_path):
    r, root = _runner(tmp_path), tmp_path / "turns"
    dest = tb.adopt(root, r, "ada", "session", "s-1", grant=_no_acl)
    (dest / "old").write_text("x")
    link = pathlib.Path(r["home"]) / "work" / "sessions" / "s-1"
    link.unlink()                       # the runner's sweep let go of it ...
    link.mkdir()
    (link / "new").write_text("y")      # ... and the person came back to the chat
    assert tb.adopt(root, r, "ada", "session", "s-1", grant=_no_acl) == dest
    assert (link / "new").read_text() == "y" and not (dest / "old").exists()
    aside = [e for e in dest.parent.iterdir() if e != dest]
    assert len(aside) == 1 and (aside[0] / "old").exists() and tb.gc_orphans(root, r) == []
    assert tb.gc_orphans(root, r, now=time.time() + tb.ADOPTED_GRACE_SECONDS + 60) == [f"ada/session/{aside[0].name}"]
    assert dest.is_dir()


@pytest.mark.parametrize("slug", ["claude", "canopy", "canopy-runner", "claude-logins", "ssh", "aws", "config"])
def test_a_folder_agents_share_is_never_adopted_as_one_agents(tb, tmp_path, slug):
    r = _runner(tmp_path)
    (pathlib.Path(r["home"]) / f".{slug}").mkdir()
    with pytest.raises(tb.Refused, match="alone"):
        tb.adopt(tmp_path / "turns", r, slug, "dot", grant=_no_acl)
    assert not (pathlib.Path(r["home"]) / f".{slug}").is_symlink()


def test_a_released_worktree_still_finds_its_repo(tb, tmp_path):
    """git writes a worktree's gitdir down resolved: one made while the clone was adopted names
    root's side, which is gone after a release."""
    r, root = _runner(tmp_path), tmp_path / "turns"
    clone = pathlib.Path(r["home"]) / "agents" / "ada"
    _git("init", "-q", str(clone))
    _git("-C", str(clone), "commit", "-q", "--allow-empty", "-m", "start")
    tb.adopt(root, r, "ada", "agent", grant=_no_acl)
    session = pathlib.Path(r["home"]) / "work" / "sessions" / "s-1"
    session.parent.mkdir(parents=True)
    _git("-C", str(clone), "worktree", "add", "-q", "--detach", str(session))
    tb.adopt(root, r, "ada", "session", "s-1", grant=_no_acl)
    tb.release(root, r, "ada", run=lambda argv, **kw: _as_me(argv))
    assert not session.is_symlink()
    _git("-C", str(session), "status")


def _git(*args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True,
                   capture_output=True, text=True)


def test_the_files_sent_with_a_turn_are_where_its_prompt_says(tb, tmp_path):
    home, sent = tmp_path / "home", tmp_path / "state" / "attachments"
    (sent / T).mkdir(parents=True)
    (sent / T / "1-image.png").write_text("png")
    (home / "work" / "attachments").mkdir(parents=True)          # one a turn made: kept, aside
    (home / "work" / "attachments" / "mine").write_text("x")
    for _ in range(2):
        tb.link_attachments(home, sent)
    assert (home / "work" / "attachments" / T / "1-image.png").read_text() == "png"
    assert [p.read_text() for p in (home / "work").glob("attachments.*/mine")] == ["x"]


def test_a_conversations_tmp_goes_when_idle(tb, tmp_path):
    r, root = _runner(tmp_path), tmp_path / "turns"
    base = tb.agent_state(root, r["id"], "ada") / "tmp"
    (base / "-plain" / "tmp").mkdir(parents=True)
    (base / "-repo" / "tmp" / "clone" / ".git").mkdir(parents=True)
    day = 86400
    calm, full = (lambda _p: 10.0), (lambda _p: 95.0)
    assert tb.gc_tmp(root, r, now=time.time() + 2 * day, disk_pct=calm) == []
    assert tb.gc_tmp(root, r, now=time.time() + 4 * day, disk_pct=calm) == ["ada/tmp/-plain"]
    assert tb.gc_tmp(root, r, now=time.time() + 2 * day, disk_pct=full) == []       # a repo: longer
    assert tb.gc_tmp(root, r, now=time.time() + 4 * day, disk_pct=full) == ["ada/tmp/-repo"]


def test_a_turn_is_given_its_own_canopy_logins_and_no_other_turns(tb, tmp_path):
    root = tmp_path / ".canopy"
    chat = "633a89ff-fa04-415b-aef9-c0998e0bc027"
    other = T.replace("0f3c", "1f3c")
    for rel in (f"agent-token/turn/{T}.token", f"agent-token/turn/{other}.token", f"chat/chat/{chat}.key",
                f"scoped/turn/{T}.token"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    assert tb.turn_login_paths(tmp_path, T, {}) == [str(root / f"agent-token/turn/{T}.token")]
    env = {"CANOPY_SCOPED_TURN": T, "CANOPY_CHAT_SESSION": chat}
    assert tb.turn_login_paths(tmp_path, T, env) == [
        str(root / f"agent-token/turn/{T}.token"), str(root / f"scoped/turn/{T}.token"),
        str(root / f"chat/chat/{chat}.key")]
    assert tb.turn_login_paths(tmp_path, T.replace("0f3c", "2f3c"), {"CANOPY_CHAT_SESSION": "../../x"}) == []


def test_an_agents_lent_logins_are_mounted_and_no_others(tb, tmp_path):
    root, r, home, cwd = _adopted(tb, tmp_path)
    (home / ".canopy" / "delegated" / "eva").mkdir(parents=True)
    tb.adopt(root, r, "ada", "connections", grant=_no_acl)
    tb.adopt(root, r, "ada", "delegated", grant=_no_acl)
    _binds, dests = tb.mirror_binds(root, r, "ada", cwd)
    assert {str(home / ".canopy" / k / "ada") for k in ("connections", "delegated")} <= set(dests)
    assert not any("eva" in d for d in dests)


def test_a_half_made_farm_is_cleared(tb, tmp_path):
    (tmp_path / ".abc.1.2").mkdir()
    tb._prune_farms(tmp_path)
    assert (tmp_path / ".abc.1.2").is_dir()                       # one being made now
    tb._prune_farms(tmp_path, now=time.time() + tb.FARM_MAKING_SECONDS + 60)
    assert not (tmp_path / ".abc.1.2").exists()


def test_old_farms_go_one_a_pass_and_never_the_last_used(tb, tmp_path):
    now = time.time()
    for i in range(5):                                            # f0 was used last, f4 longest ago
        (tmp_path / f"f{i}" / "0").mkdir(parents=True)
        os.utime(tmp_path / f"f{i}", (now - i * 60,) * 2)
    left = lambda: sorted(p.name for p in tmp_path.iterdir())  # noqa: E731
    tb._prune_farms(tmp_path, now=now)
    assert len(left()) == 5                                       # all used today
    later = now + tb.FARM_UNUSED_SECONDS + 600
    tb._prune_farms(tmp_path, now=later, mounted=lambda s: None)
    assert len(left()) == 5                                       # mounts unknown: a day, as before
    for want in (4, 3, 3):
        tb._prune_farms(tmp_path, now=later, mounted=lambda s: {"f3"})
        assert len(left()) == want
    assert left() == ["f0", "f1", "f3"]                           # a running turn has f3
    tb._prune_farms(tmp_path, now=later, mounted=lambda s: set())
    assert left() == ["f0", "f1"]


def test_the_farms_turns_have_mounted_are_read_from_their_mounts(tb, tmp_path):
    share, proc = tmp_path / "canopy-turns" / "dimagi" / "share", tmp_path / "proc"
    line = "9 8 259:1 /lib/canopy-turns/{}/share/{}/0 /home/x/.claude ro - ext4 /dev/root rw\n"
    for pid, text in (("10", line.format("dimagi", "aaa")), ("11", ""),
                      ("12", line.format("dimagi", "bbb") + line.format("other", "ccc"))):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "mountinfo").write_text(text)
    (proc / "13").mkdir()                                         # one that has just ended
    assert tb.farms_mounted(share, proc=proc) == {"aaa", "bbb"}
    assert tb.farms_mounted(share, proc=tmp_path / "none") is None


def test_a_farm_half_made_by_a_process_that_ended_is_cleared(tb, tmp_path):
    (tmp_path / f".abc.{os.getpid()}.1").mkdir()
    (tmp_path / ".abc.999999999.1").mkdir()
    tb._prune_farms(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == [f".abc.{os.getpid()}.1"]


def test_an_idle_agents_caches_are_trimmed_as_its_own_user(tb, tmp_path, monkeypatch):
    root = tmp_path / "turns"
    for slug in ("ada", "eva", "gone"):
        (tb.runner_root(root, "dimagi") / "home" / slug).mkdir(parents=True)
    uids = {"ct-dimagi-ada": 901, "ct-dimagi-eva": 902}
    monkeypatch.setattr(tb.pwd, "getpwnam", lambda n: type("P", (), {"pw_uid": uids[n], "pw_gid": uids[n]}))
    script = tmp_path / "prune_caches.py"
    calls = []
    trim = lambda: tb.trim_caches(root, lambda: {1: {"id": "dimagi"}}, script=script,  # noqa: E731
                                  running=lambda uid: uid == 902, run=lambda a, **k: calls.append((a, k)))
    assert trim() == []                                           # not installed: nothing
    script.write_text("")
    assert trim() == ["ada"]                                      # eva is running; "gone" has no user
    argv, kw = calls[0]
    home = str(tb.runner_root(root, "dimagi") / "home" / "ada")
    assert (kw["user"], kw["group"], kw["extra_groups"]) == (901, 901, []) and kw["env"]["HOME"] == home
    assert argv[argv.index("--home") + 1] == home and "--idle" in argv


def test_a_busy_agent_is_looked_after_at_its_next_idle_minute_and_then_not_for_an_hour(tb, tmp_path, monkeypatch):
    root, script, busy, swept = tmp_path / "turns", tmp_path / "prune_caches.py", {"now": True}, []
    (tb.runner_root(root, "dimagi") / "home" / "ada").mkdir(parents=True)
    script.write_text("")
    monkeypatch.setattr(tb, "_CARED_FOR", {})
    monkeypatch.setattr(tb.pwd, "getpwnam", lambda n: type("P", (), {"pw_uid": 901, "pw_gid": 901}))
    care = lambda now: tb.trim_caches(root, lambda: {1: {"id": "dimagi", "home": "/home/r"}}, now=now,  # noqa: E731
                                      script=script, running=lambda uid: busy["now"], run=lambda *a, **k: None,
                                      sweep=lambda _r, _runner, slug, run: swept.append(slug))
    assert care(10_000) == []
    busy["now"] = False
    assert care(10_060) == ["ada"] and care(10_120) == [] and swept == ["ada"]
    assert care(10_060 + tb.CACHES_EVERY) == ["ada"]


def test_an_agents_folders_are_swept_as_that_agent_in_a_sandbox(tb, tmp_path):
    runner = {"id": "dimagi", "home": "/home/cu-dimagi"}
    home = tb.runner_root(tmp_path, "dimagi") / "home" / "ada"
    home.mkdir(parents=True)
    seen = []

    def run(argv, **_k):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"freed": 5, "kept": ["x: uncommitted changes"]}\n', "")
    assert tb.sweep_home(tmp_path, runner, "ada", run=run)["freed"] == 5
    argv = seen[0]
    assert "--uid=ct-dimagi-ada" in argv and argv[-1] == "--sweep-home" and "--wait" in argv
    for prop in ("NoNewPrivileges=yes", "PrivateNetwork=yes", "ProtectHome=tmpfs", "ProtectSystem=strict",
                 f"BindPaths={home}:/home/cu-dimagi"):
        assert f"--property={prop}" in argv
    record = json.loads((tmp_path / "dimagi" / "sweeps.json").read_text())
    assert record["ada"]["kept"] == 1 and "error" not in record["ada"]
    failed = tb.sweep_home(tmp_path, runner, "ada",
                           run=lambda a, **_k: subprocess.CompletedProcess(a, 1, "", "no such unit"))
    assert failed["error"] == "no such unit"


def test_the_trimmer_takes_the_brokers_limits(tb, tmp_path):
    old = tmp_path / ".npm" / "_npx" / "x"
    old.mkdir(parents=True)
    (old / "f").write_text("x")
    os.utime(old / "f", (1, 1))
    res = subprocess.run([sys.executable, "-I", str(EC2 / "prune_caches.py"), "--home", str(tmp_path), "--idle",
                          *tb.CACHE_LIMITS], env={"HOME": str(tmp_path), "PATH": "/nonexistent"},
                         capture_output=True, text=True)
    assert res.returncode == 0 and not old.exists(), res.stdout + res.stderr


def test_a_user_with_a_process_is_running(tb):
    assert tb.uid_running(os.getuid()) and not tb.uid_running(987654321)


def test_maintain_removes_old_farms(tb, tmp_path, monkeypatch):
    root, r, _home, _cwd = _adopted(tb, tmp_path)
    share = tb.runner_root(root, r["id"]) / "share"
    now = time.time()
    for i in range(3):
        (share / f"f{i}").mkdir(parents=True)
        os.utime(share / f"f{i}", (now - i,) * 2)
    tb.maintain(root, lambda: {r["uid"]: r}, run=lambda a, **k: subprocess.CompletedProcess(a, 0, "", ""),
                now=now + tb.FARM_MIN_AGE_SECONDS + 60)
    assert sorted(p.name for p in share.iterdir()) == ["f0", "f1"]


# ── the runner's half ────────────────────────────────────────────────────────

def test_a_login_staged_mid_turn_is_opened_to_the_turn(cloud_runner, monkeypatch, tmp_path):
    home, turns = tmp_path / "home", tmp_path / "turns"
    monkeypatch.setattr(cloud_runner.pathlib.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    folder = turns / "dimagi" / "agents" / "eva" / "delegated" / "_"
    (folder / "google").mkdir(parents=True)
    (home / ".canopy" / "delegated").mkdir(parents=True)
    (home / ".canopy" / "delegated" / "eva").symlink_to(folder)
    own = home / ".canopy" / "delegated" / "ada"                    # not adopted: left private
    own.mkdir()
    for f in (folder / "google" / "a.json", own / "a.json"):
        f.write_text("{}")
        os.chmod(f, 0o600)
    cloud_runner._open_staged("eva")
    cloud_runner._open_staged("ada")
    assert (folder / "google" / "a.json").stat().st_mode & 0o777 == 0o660
    assert (own / "a.json").stat().st_mode & 0o777 == 0o600


def test_a_turn_with_no_chat_and_its_own_folder_are_adopted(cloud_runner, tmp_path):
    home = tmp_path / "h"
    cwd = home / "work" / "agents" / "hal" / "0f3c2a1e"
    for own in (".hal", ".canopy/delegated/hal", ".canopy/coach/hal", ".canopy/delegated/eva"):
        (home / own).mkdir(parents=True)
    got = cloud_runner.turn_user_adoptions("hal", cwd, {}, home=home, work_dir=str(home / "work"))
    assert got == [("agent", ""), ("worktree", "0f3c2a1e"),
                   ("transcripts", cloud_runner._encode_project_dir(cwd)), ("connections", ""),
                   ("dot", ""), ("delegated", ""), ("coach", "")]
    with pytest.raises(OSError):   # another agent's
        cloud_runner.turn_user_adoptions("eva", cwd, {}, home=home, work_dir=str(home / "work"))


def test_a_worktree_of_another_repo_is_left_to_the_runner(cloud_runner, tmp_path):
    home = tmp_path / "h"
    clone, session = home / "agents" / "hal", home / "work" / "sessions" / "s-1"
    (clone / ".git" / "worktrees" / "s-1").mkdir(parents=True)
    session.mkdir(parents=True)
    adopt = lambda: cloud_runner.turn_user_adoptions("hal", session, {}, home=home,  # noqa: E731
                                                     work_dir=str(home / "work"))
    (session / ".git").write_text(f"gitdir: {clone}/.git/worktrees/s-1\n")
    assert ("session", "s-1") in adopt()
    (session / ".git").write_text(f"gitdir: {home}/work/repos/.clones/canopy-web.git/worktrees/s-1\n")
    with pytest.raises(OSError, match="another repo"):
        adopt()


def test_a_turns_attachments_are_adopted_and_a_shared_dot_folder_never_stops_it(cloud_runner, monkeypatch, tmp_path):
    asked = []

    def broker(op, body=b"", **f):
        asked.append((op, f.get("kind")))
        if f.get("kind") == "dot":
            raise OSError("That folder isn't the agent's alone.")
        return {"ok": True, "attempt": str(tmp_path)}
    monkeypatch.setattr(cloud_runner, "_turn_broker", broker)
    monkeypatch.setattr(cloud_runner, "turn_user_adoptions", lambda *a, **k: [("agent", ""), ("dot", "")])
    monkeypatch.setattr(cloud_runner, "ATTACHMENT_DIR", tmp_path / "attachments")
    (tmp_path / "attachments" / T).mkdir(parents=True)
    assert cloud_runner._turn_user_attempt(T, ["claude"], tmp_path, {}, False) == tmp_path
    assert asked == [("adopt", "agent"), ("adopt", "dot"), ("adopt", "attachments"), ("spawn", None)]


def test_a_turn_that_fell_back_to_the_runner_is_counted(cloud_runner, monkeypatch, tmp_path):
    def new_daemon():
        for name in ("_TURN_USER_FALLBACKS", "_TURN_USER_RUNS", "_TURN_USER_BY_DESIGN"):
            monkeypatch.setattr(cloud_runner, name, cloud_runner.collections.deque(maxlen=200))
        monkeypatch.setattr(cloud_runner, "_TURN_USER_FALLBACKS_LOADED", cloud_runner.threading.Event())
    monkeypatch.setattr(cloud_runner, "TURN_USER_FALLBACKS_FILE", tmp_path / "fallbacks.json")
    new_daemon()
    assert cloud_runner._turn_user_tally() == ""
    cloud_runner._note_turn_user_fallback(T, cloud_runner._RUNS_AS_THE_RUNNER, "eva")     # by design
    for slug in ("hal", "ada", "hal"):
        cloud_runner._note_turn_user(T, cloud_runner._TURN_USER_RUNS, slug)
    assert cloud_runner._turn_user_fallback_note() == ""
    cloud_runner._note_turn_user_fallback(T, "That runner has no home the broker knows.")
    assert "1 recent turn ran as the runner" in cloud_runner._turn_user_fallback_note()
    assert cloud_runner._turn_user_fallback_note(now=time.time() + 2 * 86400) == ""
    new_daemon()                                                  # a release: still said, and added to
    assert "1 recent turn ran as the runner" in cloud_runner._turn_user_fallback_note()
    new_daemon()
    cloud_runner._note_turn_user_fallback(T, "again")
    assert "2 recent turns ran as the runner" in cloud_runner._turn_user_fallback_note()
    assert cloud_runner._turn_user_tally() == (
        "as their own user in the last day: ada 1, hal 2; as the runner by design: eva 1")
    assert cloud_runner._turn_user_tally(now=time.time() + 2 * 86400) == ""
    (tmp_path / "fallbacks.json").write_text('{"fallbacks": [1, ["x"], null]}')
    new_daemon()
    assert cloud_runner._turn_user_fallback_note() == ""          # an unreadable record is none


def test_the_runner_can_read_what_a_turn_user_made_private(cloud_runner, tmp_path):
    private, objects, outside = tmp_path / "t" / "a.jsonl", tmp_path / "t" / "obj", tmp_path / "outside"
    (tmp_path / "t").mkdir(mode=0o700)
    for f, mode in ((private, 0o600), (objects, 0o400), (outside, 0o600)):
        f.write_text("x")
        os.chmod(f, mode)
    (tmp_path / "t" / "link").symlink_to(outside)
    assert cloud_runner.open_to_runner(tmp_path / "t") == 3
    modes = [p.stat().st_mode & 0o777 for p in (tmp_path / "t", private, objects, outside)]
    assert modes == [0o770, 0o660, 0o440, 0o600]                 # a link is never followed
    assert cloud_runner.open_to_runner(tmp_path / "t") == 0


def test_an_adopted_session_is_swept_like_any_other(cloud_runner, monkeypatch, tmp_path):
    """The broker leaves a link where it adopted a folder. A sweep that skips links would never let
    go of one, and the disk would fill with every conversation the box ever had."""
    turns, sessions = tmp_path / "turns", tmp_path / "work" / "sessions"
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "SCRATCH_ROOT", str(tmp_path / "scratch"))
    folder, elsewhere = turns / "dimagi" / "agents" / "ada" / "session" / "s-1", tmp_path / "elsewhere"
    for d in (folder, elsewhere, sessions):
        d.mkdir(parents=True)
    (folder / "f").write_text("x" * 100)
    (sessions / "s-1").symlink_to(folder)
    (sessions / "other").symlink_to(elsewhere)
    old = time.time() - 30 * 86400
    for p in (folder / "f", folder):
        os.utime(p, (old, old))
    assert [p for p, _age in cloud_runner._scratch_candidates(time.time())] == [sessions / "s-1"]
    link = sessions / "s-1"
    assert not cloud_runner._touched_since(link, time.time() - 86400) and cloud_runner._entry_bytes(link) == 100
    assert cloud_runner._reap(link)
    assert not link.is_symlink() and (folder / "f").exists()        # the broker removes the folder ...
    assert folder.stat().st_mtime > time.time() - 60                # ... a day from now


def test_a_finished_turns_adopted_worktree_is_released(cloud_runner, monkeypatch, tmp_path):
    turns, work, clone = tmp_path / "turns", tmp_path / "work", tmp_path / "agents" / "ada"
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(work))
    _git("init", "-q", str(clone))
    _git("-C", str(clone), "commit", "-q", "--allow-empty", "-m", "start")
    path = work / "agents" / "ada" / "0f3c2a1e"
    path.parent.mkdir(parents=True)
    _git("-C", str(clone), "worktree", "add", "-q", "--detach", str(path))
    folder = turns / "dimagi" / "agents" / "ada" / "worktree" / "0f3c2a1e"
    folder.parent.mkdir(parents=True)
    path.rename(folder)
    path.symlink_to(folder)
    assert cloud_runner._is_agent_worktree(path)
    (folder / "new").write_text("unsaved")
    assert not cloud_runner._release_agent_worktree(path) and path.is_symlink()
    (folder / "new").unlink()
    assert cloud_runner._release_agent_worktree(path)
    assert not path.is_symlink() and folder.is_dir()
    assert not list((clone / ".git" / "worktrees").glob("*"))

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
    assert [k for k, _n in got] == ["agent", "session", "transcripts", "gog", "connections"]
    assert got[1] == ("session", "abc")
    assert got[2] == ("transcripts", cloud_runner._encode_project_dir(home / "work" / "sessions" / "abc" / "sub"))
    assert [k for k, _n in cloud_runner.turn_user_adoptions("hal", home / "agents" / "hal", {}, home=home,
                                                            work_dir=work)] == ["agent", "transcripts",
                                                                                "connections"]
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
