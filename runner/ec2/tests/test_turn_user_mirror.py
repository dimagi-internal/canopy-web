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
import pwd
import shutil
import subprocess
import sys
import tempfile
import time
import types

import pytest
import turn_farm
import turn_folders
import turn_self_check
import turn_upkeep
import turn_users
from turn_broker_fakes import a_runner as _runner
from turn_broker_fakes import fake_host

EC2 = pathlib.Path(__file__).resolve().parent.parent
T = "0f3c2a1e-1111-4222-8333-444455556666"


@pytest.fixture
def tb():
    spec = importlib.util.spec_from_file_location("turn_broker", EC2 / "turn_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
    assert dest == turn_folders.adopted_path(tmp_path / "turns", "dimagi", "ada", "agent")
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
    assert turn_folders.gc_orphans(tmp_path / "turns", r) == []                   # within the grace
    later = dest.stat().st_mtime + turn_folders.ADOPTED_GRACE_SECONDS + 1
    assert turn_folders.gc_orphans(tmp_path / "turns", r, now=later) == \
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
    tb.adopt(root, r, "ada", "transcripts", turn_folders.encode_project_dir(cwd), grant=_no_acl)
    return root, r, home, cwd


def test_a_turn_sees_its_clone_and_its_own_session_only(tb, tmp_path):
    root, r, home, cwd = _adopted(tb, tmp_path)
    binds, dests = tb.mirror_binds(root, r, "ada", cwd)
    transcripts = home / ".claude" / "projects" / turn_folders.encode_project_dir(cwd)
    assert dests == [str(home / "agents" / "ada"), cwd, str(transcripts)]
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


def test_the_file_of_values_read_on_use_reaches_the_turn(tb):
    env = {"CANOPY_AGENT_ENV_FILE": "/made-up/t/env", "CANOPY_ON_USE_FILE": "/made-up/t/on-use"}
    assert tb.turn_file_paths(env, ["claude"]) == ["/made-up/t/env", "/made-up/t/on-use"]


def test_a_turn_file_is_copied_as_the_runner_and_handed_to_the_turn(tb, tmp_path):
    r = _runner(tmp_path)
    caller = pathlib.Path(r["home"]) / ".canopy" / "caller" / "t.json"
    caller.parent.mkdir(parents=True)
    caller.write_text('{"who": "x"}')
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw.get("user")))
        if argv[0] == "setfacl":
            return subprocess.CompletedProcess(argv, 0, "", "")
        return _as_me(argv)
    [(src, dest)] = tb.snapshot_files([str(caller)], r, tmp_path / "files-1", os.getuid(), os.getgid(), run=run)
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
    with pytest.raises(tb.Refused, match="runner's own"):
        tb.snapshot_files(["/etc/shadow"], r, tmp_path / "files-1", os.getuid(), os.getgid(), run=_as_me)


# ── a locked runner's turn users ─────────────────────────────────────────────

def test_no_egress_record_counts_as_locked(tb, tmp_path):
    assert tb.runner_locked("dimagi", tmp_path / "none.json") is True
    state = tmp_path / "egress.state.json"
    state.write_text(json.dumps({"applied": {"dimagi": False, "marshellis": True}}))
    assert tb.runner_locked("dimagi", state) is False
    assert tb.runner_locked("marshellis", state) is True
    assert tb.runner_locked("new-one", state) is True


def test_a_locked_runners_turn_user_reaches_only_its_proxy():
    assert turn_users.turn_egress_rules(64001, 1001, locked=False) == []
    rules = turn_users.turn_egress_rules(64001, 1001, locked=True)
    assert rules == [["-m", "owner", "--uid-owner", "64001", "-o", "lo", "-p", "tcp", "--dport",
                      str(turn_users.egress_port(1001)), "-j", "RETURN"],
                     ["-m", "owner", "--uid-owner", "64001", "-j", "REJECT"]]


class _Tables:
    """iptables with the turn users' chain in it: `-S` prints it, and a load changes all of it or none."""

    def __init__(self, rules=(), refuse=lambda argv: False):
        self.rules, self.refuse, self.ran = list(rules), refuse, []

    def __call__(self, argv, **kw):
        self.ran.append(argv)
        out, code = "", 0
        chain = turn_users.TURN_EGRESS_CHAIN
        if self.refuse(argv):
            code = 1
        elif argv[1] == "-S":
            out = "\n".join([f"-N {chain}", *(f"-A {chain} {r}" for r in self.rules)]) + "\n"
        elif argv[1] == "-C":
            code = 1
        elif argv[0] == "iptables-restore":
            assert "--noflush" in argv
            first, *lines, last = kw["input"].splitlines()
            assert (first, last) == ("*filter", "COMMIT")
            rules = list(self.rules)
            for line in lines:
                flag, name, rule = line.split(" ", 2)
                assert name == chain
                if flag == "-A":
                    rules.append(rule)
                elif rule in rules:
                    rules.remove(rule)
                else:
                    code = 1
            if not code:
                self.rules = rules
        return subprocess.CompletedProcess(argv, code, out, "")


THEIRS = "-m owner --uid-owner 64002 -j REJECT --reject-with icmp-port-unreachable"
#: As iptables prints a rule, which is not word for word how it was given.
STORED = "-o lo -p tcp -m owner --uid-owner 64001 -m tcp --dport 20001 -j RETURN"


def test_a_turn_users_rules_are_replaced_in_one_step_and_no_one_elses(tb, monkeypatch):
    monkeypatch.setattr(tb.shutil, "which", lambda name: None)       # no ip6tables
    box = _Tables([STORED, THEIRS])
    tb.sync_turn_egress(64001, 1001, True, run=box)
    assert ["iptables", "-I", "OUTPUT", "1", "-j", turn_users.TURN_EGRESS_CHAIN] in box.ran
    want = [" ".join(r) for r in turn_users.turn_egress_rules(64001, 1001, True)]
    assert box.rules == [THEIRS, *want]
    assert not any(a[1] in ("-D", "-A", "-F") for a in box.ran)
    box.ran.clear()
    tb.sync_turn_egress(64001, 1001, True, run=box)                 # as they must be: nothing to load
    assert not any(a[0] == "iptables-restore" for a in box.ran)
    tb.sync_turn_egress(64001, 1001, False, run=box)
    assert box.rules == [THEIRS]


@pytest.mark.parametrize("refused", [
    lambda argv: argv[0] == "iptables-restore", lambda argv: argv[1] == "-S",
    lambda argv: argv[1] in ("-I", "-C")], ids=["load", "list", "jump"])
def test_a_rule_that_wont_go_in_refuses_a_locked_turn_and_leaves_the_old(tb, monkeypatch, refused):
    monkeypatch.setattr(tb.shutil, "which", lambda name: None)
    box = _Tables([STORED, THEIRS], refused)
    with pytest.raises(tb.Refused):
        tb.sync_turn_egress(64001, 1001, True, run=box)
    assert box.rules == [STORED, THEIRS]


def test_a_chain_changed_between_list_and_load_is_read_again(tb, monkeypatch):
    monkeypatch.setattr(tb.shutil, "which", lambda name: None)
    box, moved = _Tables([STORED]), []

    def run(argv, **kw):
        if argv[0] == "iptables-restore" and not moved:
            moved.append(box.rules.pop())
        return box(argv, **kw)
    tb.sync_turn_egress(64001, 1001, True, run=run)
    assert box.rules == [" ".join(r) for r in turn_users.turn_egress_rules(64001, 1001, True)]


# ── an agent's user is its own ───────────────────────────────────────────────

def test_an_agent_never_gets_a_user_another_agent_has(tb, monkeypatch):
    """Runner `x`'s agent `y-z` and runner `x-y`'s agent `z` have one name; the first made keeps it."""
    assert tb.turn_user("x", "y-z") == tb.turn_user("x-y", "z")
    users = {}

    def getpwnam(name):
        return users[name]

    def run(argv, **kw):
        assert argv[0] == "useradd"
        users[argv[-1]] = types.SimpleNamespace(pw_uid=64001, pw_gid=64001, pw_dir=argv[argv.index("--home-dir") + 1])
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(turn_users.pwd, "getpwnam", getpwnam)
    root = pathlib.Path("/var/lib/canopy-turns")
    first = tb.turn_home(root, "x", "y-z")
    for _ in range(2):
        assert tb.ensure_user(tb.turn_user("x", "y-z"), first, run) == (64001, 64001)
    with pytest.raises(tb.Refused, match="has that user name"):
        tb.ensure_user(tb.turn_user("x-y", "z"), tb.turn_home(root, "x-y", "z"), run)


# ── sharing a folder a turn can write ────────────────────────────────────────

@pytest.fixture
def shared_tree(tmp_path):
    """A turn's tree, with links in it to what is outside."""
    tree, outside = tmp_path / "tree", tmp_path / "outside"
    (tree / "sub").mkdir(parents=True)
    outside.mkdir()
    for f in (tree / "a", tree / "sub" / "b", outside / "secret", outside / "named-twice"):
        f.write_text("x")
        f.chmod(0o600)
    (tree / "link").symlink_to(outside / "secret")
    (tree / "sub" / "folder-link").symlink_to(outside)
    os.mkfifo(tree / "pipe")
    os.link(outside / "named-twice", tree / "hard")
    return tree


def _granted(tree, owners, during=lambda: None):
    """{path: the entries it was given} of one `grant_both`, by the files `setfacl` was handed."""
    seen = {}

    def run(argv, **kw):
        assert argv[:2] == ["setfacl", "-m"] and "-R" not in argv
        for path in argv[argv.index("--") + 1:]:
            assert path.startswith("/proc/self/fd/") and int(path.rpartition("/")[2]) in kw["pass_fds"]
            seen[os.readlink(path)] = argv[2]
        during()
        return subprocess.CompletedProcess(argv, 0, "", "")
    turn_folders.grant_both(tree, "ct-dimagi-ada", "cu-dimagi", run, owners=owners)
    return seen


def test_a_tree_is_shared_by_the_files_in_it_and_no_link_is_followed(shared_tree):
    seen = _granted(shared_tree, (os.getuid() + 1, os.getuid()))
    assert set(seen) == {str(shared_tree), str(shared_tree / "sub"), str(shared_tree / "a"),
                         str(shared_tree / "sub" / "b")}
    assert "d:u:ct-dimagi-ada:rwX" in seen[str(shared_tree)] and "d:" not in seen[str(shared_tree / "a")]
    # A file with a second name is the turn's to share only when the file is its own.
    assert str(shared_tree / "hard") in _granted(shared_tree, (os.getuid(), os.getuid() + 1))


def test_a_folder_swapped_for_a_link_meanwhile_is_not_followed(shared_tree, monkeypatch):
    monkeypatch.setattr(turn_folders, "GRANT_BATCH", 1)
    outside = shared_tree.parent / "outside"

    def swap():
        if not (shared_tree / "sub").is_symlink():
            (shared_tree / "sub").rename(shared_tree / "was-sub")
            (shared_tree / "sub").symlink_to(outside)
    assert not any(p.startswith(str(outside)) for p in _granted(shared_tree, (os.getuid(), 0), swap))


def test_only_the_turns_and_the_runners_files_are_shared(shared_tree):
    with pytest.raises(turn_folders.Refused, match="agent's"):
        _granted(shared_tree, (os.getuid() + 1, os.getuid() + 2))


@pytest.mark.skipif(not shutil.which("setfacl"), reason="no setfacl here")
def test_the_real_setfacl_shares_what_it_is_handed(shared_tree):
    me = pwd.getpwuid(os.getuid()).pw_name
    turn_folders.grant_both(shared_tree, me, me)
    acl = "system.posix_acl_access"
    assert os.getxattr(shared_tree / "sub" / "b", acl) and os.getxattr(shared_tree, "system.posix_acl_default")
    assert acl not in os.listxattr(shared_tree.parent / "outside" / "secret")
    assert (shared_tree / "a").stat().st_mode & 0o070 == 0o070       # the mask: both read and write it


# ── through the broker ───────────────────────────────────────────────────────

def test_a_mirror_spawn_mounts_the_agents_folders_and_its_files(tb, tmp_path, monkeypatch):
    root, r, home, cwd = _adopted(tb, tmp_path)
    caller = home / ".canopy" / "caller" / "t.json"
    caller.parent.mkdir(parents=True)
    caller.write_text("{}")
    monkeypatch.setattr(tb, "plugin_share", lambda *a, **k: [])
    (home / "agents" / "ada").unlink()                 # the runner's own clone, beside the agent's
    (home / "agents" / "ada").mkdir()
    host = fake_host(tb, run=lambda argv, **kw: _as_me(argv) if argv[0] == "cp"
                     else subprocess.CompletedProcess(argv, 0, "", ""))
    calls = host.calls
    broker = tb.TurnBroker(root, host)
    env = {"CANOPY_CALLER": str(caller), "PATH": "/usr/bin"}
    body = json.dumps(env).encode()
    reply = broker.spawn({"turn": T, "slug": "ada", "argv": ["claude", "-p"], "cwd": cwd, "stdin": True,
                          "size": len(body)}, body, r)
    assert reply["ok"]
    # The turn user's own, or Claude Code runs none of its plugins' hooks.
    assert (tb.turn_home(root, r["id"], "ada") / turn_users.PLUGIN_DATA_REL).is_dir()
    unit = next(c for c in calls if c[0] == "systemd-run")
    props = [a.split("=", 1)[1] for a in unit if a.startswith("--property=")]
    rw = next(p for p in props if p.startswith("BindPaths="))
    assert f":{home} " in rw and f":{home / 'agents' / 'ada'}" in rw and f":{cwd}" in rw
    # Its /tmp is the conversation's, and an adopted folder is written at its real path too.
    tmp = tb.agent_state(root, r["id"], "ada") / "tmp" / turn_folders.encode_project_dir(cwd)
    assert f"{tmp / 'tmp'}:/tmp" in rw and f"{tmp / 'var-tmp'}:/var/tmp" in rw
    assert not any(a == "--property=PrivateTmp=yes" for a in unit)
    writable = next(p for p in props if p.startswith("ReadWritePaths="))
    assert f"-{turn_folders.adopted_path(root, r['id'], 'ada', 'agent')}" in writable.split()
    ro = next(p for p in props if p.startswith("BindReadOnlyPaths="))
    assert f"/files-1/0:{caller.parent}" in ro.split("=", 1)[1]
    # What the agent is installed from: there to read, never to write.
    assert f"-{home / 'agents' / 'ada'}:{tb.CLONE_SOURCE}" in ro.split("=", 1)[1].split()
    written = json.loads((pathlib.Path(reply["attempt"]) / "env.json").read_text())
    assert written["HOME"] == str(home) and written["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert written["TMPDIR"] == "/tmp"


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
    assert not (home / link).is_symlink() and (home / turn_users.PLUGIN_DATA_REL).is_dir()
    assert list(outside.iterdir()) == [] and outside.stat().st_mode & 0o777 == 0o700


def test_a_spawn_with_a_runner_login_folder_is_refused(tb, tmp_path):
    root, r, home, cwd = _adopted(tb, tmp_path)
    broker = tb.TurnBroker(root, fake_host(tb))
    body = json.dumps({"CLAUDE_CONFIG_DIR": str(home / ".claude-logins" / "x")}).encode()
    with pytest.raises(tb.Refused, match="Claude login"):
        broker.spawn({"turn": T, "slug": "ada", "argv": ["claude"], "cwd": cwd, "stdin": False,
                      "size": len(body)}, body, r)


def test_a_turn_with_no_chat_runs_in_its_own_adopted_worktree(tb, tmp_path):
    root, r, home, _cwd = _adopted(tb, tmp_path)
    cwd = str(home / "work" / "agents" / "ada" / "0f3c2a1e")
    tb.adopt(root, r, "ada", "worktree", "0f3c2a1e", grant=_no_acl)
    _binds, dests = tb.mirror_binds(root, r, "ada", cwd)
    assert cwd in dests and str(home / "agents" / "ada") in dests


def test_only_the_agent_and_its_runner_pass_into_its_state(tmp_path):
    """Adopted folders are 0755 more often than not: out of the runner's private home, any other
    agent's turn user could read them. One setfacl, so no turn running in it is shut out meanwhile."""
    calls = []
    turn_folders.close_state(tmp_path, "ct-dimagi-ada", "cu-dimagi",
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
    assert len(aside) == 1 and (aside[0] / "old").exists() and turn_folders.gc_orphans(root, r) == []
    later = time.time() + turn_folders.ADOPTED_GRACE_SECONDS + 60
    assert turn_folders.gc_orphans(root, r, now=later) == [f"ada/session/{aside[0].name}"]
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

    def gone(days, pct, mounted=lambda _b: set()):
        return list(turn_folders.gc_tmp(root, r, now=time.time() + days * day, disk_pct=pct, mounted=mounted))
    assert gone(2, calm) == []
    assert gone(4, calm, lambda _b: {"-plain"}) == gone(4, calm, lambda _b: None) == []   # running; can't tell
    assert gone(4, calm) == ["ada/tmp/-plain"]
    assert gone(2, full) == []       # a repo: longer
    assert gone(4, full) == ["ada/tmp/-repo"]


def _installed(folder: pathlib.Path) -> pathlib.Path:
    """A clone with unsaved work, and what an install put beside it."""
    (folder / ".git").mkdir(parents=True)
    (folder / "work.py").write_text("unsaved")
    (folder / "package.json").write_text("{}")
    (folder / "pyproject.toml").write_text("")
    for dep in ("node_modules/pkg/node_modules/deep", ".venv/lib"):
        (folder / dep).mkdir(parents=True)
        (folder / dep / "f").write_bytes(b"x" * 100_000)
    return folder


def test_a_filling_disk_takes_idle_conversations_installs_longest_idle_first(tb, tmp_path):
    """A fleet's machine lives about a day: a clone in /tmp was kept 72 hours, installs and all."""
    r, root, hour = _runner(tmp_path), tmp_path / "turns", 3600
    state = tb.agent_state(root, r["id"], "ada")
    older, newer, running, talking = (_installed(state / "tmp" / c / "tmp" / "clone")
                                      for c in ("-older", "-newer", "-running", "-talking"))
    (older / "vendored" / "node_modules" / "theirs").mkdir(parents=True)      # no package.json: no install's
    outside = tmp_path / "elsewhere"
    (outside / "keep").mkdir(parents=True)
    (older / "linked").mkdir()
    (older / "linked" / "package.json").write_text("{}")
    (older / "linked" / "node_modules").symlink_to(outside)
    ahead = time.time() + 400 * 86400
    os.utime(older / "work.py", (ahead, ahead))                              # an archive's date is not use
    now = time.time() + 3 * hour
    for top in (state / "tmp" / "-newer").rglob("*"):
        os.utime(top, (now - 2.5 * hour,) * 2, follow_symlinks=False)
    os.utime(state / "tmp" / "-newer", (now - 2.5 * hour,) * 2)
    said = state / "transcripts" / "-talking" / "s.jsonl"
    said.parent.mkdir(parents=True)
    said.write_text("{}")
    os.utime(said, (now - 60,) * 2)
    mounted = lambda _base: {"-running"}  # noqa: E731

    assert turn_folders.gc_tmp(root, r, now=now, disk_pct=lambda _p: 50.0, mounted=mounted) == {}
    asked = iter([95.0] * 6 + [50.0] * 99)       # per folder, then the running one and `older`: relieved
    gone = turn_folders.gc_tmp(root, r, now=now, disk_pct=lambda _p: next(asked), mounted=mounted)
    assert list(gone) == ["ada/tmp/-older"] and gone["ada/tmp/-older"] >= 200_000
    assert sorted(p.name for p in older.iterdir()) == [".git", "linked", "package.json", "pyproject.toml",
                                                       "vendored", "work.py"]
    assert (older / "vendored" / "node_modules" / "theirs").is_dir() and (outside / "keep").is_dir()
    assert (newer / "node_modules").is_dir()
    gone = turn_folders.gc_tmp(root, r, now=now, disk_pct=lambda _p: 95.0, mounted=mounted)
    assert list(gone) == ["ada/tmp/-newer"]                       # `older` has nothing left to take
    assert (running / "node_modules").is_dir() and (talking / "node_modules").is_dir()
    assert all((c / "work.py").read_text() == "unsaved" for c in (older, newer, running, talking))


def test_a_conversation_given_a_turn_during_the_pass_keeps_its_installs(tb, tmp_path):
    r, root = _runner(tmp_path), tmp_path / "turns"
    clone = _installed(tb.agent_state(root, r["id"], "ada") / "tmp" / "-c" / "tmp" / "clone")
    now = time.time() + 5 * 3600

    def a_turn_starts(base):
        os.utime(base / "-c", (now + 1,) * 2)
        return set()
    assert turn_folders.gc_tmp(root, r, now=now, disk_pct=lambda _p: 95.0, mounted=a_turn_starts) == {}
    assert (clone / "node_modules").is_dir()


def test_the_conversations_running_are_read_from_their_mounts(tmp_path):
    base = tmp_path / "var" / "dimagi" / "agents" / "ada" / "tmp"
    (tmp_path / "proc" / "7").mkdir(parents=True)
    (tmp_path / "proc" / "7" / "mountinfo").write_text(
        "830 765 259:1 /lib/canopy-turns/dimagi/agents/ada/tmp/-a/tmp /tmp rw - ext4 /dev/root rw\n"
        "831 765 259:1 /lib/canopy-turns/other/agents/ada/tmp/-b/tmp /tmp rw - ext4 /dev/root rw\n")
    assert turn_farm.mounted_under(base, 4, proc=tmp_path / "proc") == {"-a"}


def test_temp_folders_are_cleared_on_time_and_what_went_is_left_for_the_runner(tmp_path, monkeypatch):
    r = _runner(tmp_path)
    (tmp_path / "turns" / r["id"]).mkdir(parents=True)
    monkeypatch.setitem(turn_upkeep._TMP_GC, "at", 0.0)
    pct = [95.0]

    def at(now):
        return turn_upkeep.clear_tmp(tmp_path / "turns", lambda: {r["uid"]: r}, now=now,
                                     disk_pct=lambda _p: pct[0], gc=lambda *_a: {"ada/tmp/-c": 5 * 2**20})
    assert at(10_000) and not at(11_000) and at(11_800)          # half an hour on a filling disk
    pct[0] = 40.0
    assert not at(13_700) and at(15_400)
    assert json.loads((tmp_path / "turns" / r["id"] / "tmp-sweep.json").read_text()) == {
        "at": 15_400, "freed": 5 * 2**20, "conversations": 1}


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


def test_a_half_made_farm_is_cleared(tmp_path):
    making = tmp_path / f".abc.{os.getpid()}.2"                       # its maker is running, here
    making.mkdir()
    turn_farm.prune_farms(tmp_path)
    assert making.is_dir()                                        # one being made now
    turn_farm.prune_farms(tmp_path, now=time.time() + turn_farm.FARM_MAKING_SECONDS + 60)
    assert not making.exists()


def test_old_farms_go_one_a_pass_and_never_the_last_used(tmp_path):
    now = time.time()
    for i in range(5):                                            # f0 was used last, f4 longest ago
        (tmp_path / f"f{i}" / "0").mkdir(parents=True)
        os.utime(tmp_path / f"f{i}", (now - i * 60,) * 2)
    left = lambda: sorted(p.name for p in tmp_path.iterdir())  # noqa: E731
    turn_farm.prune_farms(tmp_path, now=now)
    assert len(left()) == 5                                       # all used today
    later = now + turn_farm.FARM_UNUSED_SECONDS + 600
    turn_farm.prune_farms(tmp_path, now=later, mounted=lambda s: None)
    assert len(left()) == 5                                       # mounts unknown: a day, as before
    for want in (4, 3, 3):
        turn_farm.prune_farms(tmp_path, now=later, mounted=lambda s: {"f3"})
        assert len(left()) == want
    assert left() == ["f0", "f1", "f3"]                           # a running turn has f3
    turn_farm.prune_farms(tmp_path, now=later, mounted=lambda s: set())
    assert left() == ["f0", "f1"]


def test_the_farms_turns_have_mounted_are_read_from_their_mounts(tmp_path):
    share, proc = tmp_path / "canopy-turns" / "dimagi" / "share", tmp_path / "proc"
    line = "9 8 259:1 /lib/canopy-turns/{}/share/{}/0 /home/x/.claude ro - ext4 /dev/root rw\n"
    for pid, text in (("10", line.format("dimagi", "aaa")), ("11", ""),
                      ("12", line.format("dimagi", "bbb") + line.format("other", "ccc"))):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "mountinfo").write_text(text)
    (proc / "13").mkdir()                                         # one that has just ended
    assert turn_farm.farms_mounted(share, proc=proc) == {"aaa", "bbb"}
    assert turn_farm.farms_mounted(share, proc=tmp_path / "none") is None


def test_a_farm_half_made_by_a_process_that_ended_is_cleared(tmp_path):
    (tmp_path / f".abc.{os.getpid()}.1").mkdir()
    (tmp_path / ".abc.999999999.1").mkdir()
    turn_farm.prune_farms(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == [f".abc.{os.getpid()}.1"]


def test_an_idle_agents_caches_are_trimmed_as_its_own_user(tb, tmp_path, monkeypatch):
    root = tmp_path / "turns"
    for slug in ("ada", "eva", "gone"):
        (tb.runner_root(root, "dimagi") / "home" / slug).mkdir(parents=True)
    uids = {"ct-dimagi-ada": 901, "ct-dimagi-eva": 902}
    monkeypatch.setattr(turn_users.pwd, "getpwnam", lambda n: type("P", (), {"pw_uid": uids[n], "pw_gid": uids[n]}))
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
    monkeypatch.setattr(turn_upkeep, "_CARED_FOR", {})
    monkeypatch.setattr(turn_users.pwd, "getpwnam", lambda n: type("P", (), {"pw_uid": 901, "pw_gid": 901}))
    care = lambda now: tb.trim_caches(root, lambda: {1: {"id": "dimagi", "home": "/home/r"}}, now=now,  # noqa: E731
                                      script=script, running=lambda uid: busy["now"], run=lambda *a, **k: None,
                                      sweep=lambda _r, _runner, slug, run: swept.append(slug))
    assert care(10_000) == []
    busy["now"] = False
    assert care(10_060) == ["ada"] and care(10_120) == [] and swept == ["ada"]
    assert care(10_060 + turn_upkeep.CACHES_EVERY) == ["ada"]


def test_an_agents_folders_are_swept_as_that_agent_in_a_sandbox(tb, tmp_path):
    runner = {"id": "dimagi", "home": "/home/cu-dimagi"}
    home = tb.runner_root(tmp_path, "dimagi") / "home" / "ada"
    home.mkdir(parents=True)
    seen = []

    def run(argv, **_k):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"freed": 5, "kept": ["x: uncommitted changes"]}\n', "")
    assert turn_upkeep.sweep_home(tmp_path, runner, "ada", run=run)["freed"] == 5
    argv = seen[0]
    assert "--uid=ct-dimagi-ada" in argv and argv[-1] == "--sweep-home" and "--wait" in argv
    for prop in ("NoNewPrivileges=yes", "PrivateNetwork=yes", "ProtectHome=tmpfs", "ProtectSystem=strict",
                 f"BindPaths={home}:/home/cu-dimagi"):
        assert f"--property={prop}" in argv
    record = json.loads((tmp_path / "dimagi" / "sweeps.json").read_text())
    assert record["ada"]["kept"] == 1 and "error" not in record["ada"]
    failed = turn_upkeep.sweep_home(tmp_path, runner, "ada",
                           run=lambda a, **_k: subprocess.CompletedProcess(a, 1, "", "no such unit"))
    assert failed["error"] == "no such unit"


def test_the_trimmer_takes_the_brokers_limits(tmp_path):
    old = tmp_path / ".npm" / "_npx" / "x"
    old.mkdir(parents=True)
    (old / "f").write_text("x")
    os.utime(old / "f", (1, 1))
    res = subprocess.run([sys.executable, "-I", str(EC2 / "prune_caches.py"), "--home", str(tmp_path), "--idle",
                          *turn_upkeep.CACHE_LIMITS], env={"HOME": str(tmp_path), "PATH": "/nonexistent"},
                         capture_output=True, text=True)
    assert res.returncode == 0 and not old.exists(), res.stdout + res.stderr


def test_a_user_with_a_process_is_running():
    assert turn_users.uid_running(os.getuid()) and not turn_users.uid_running(987654321)


def test_maintain_removes_old_farms(tb, tmp_path, monkeypatch):
    root, r, _home, _cwd = _adopted(tb, tmp_path)
    share = tb.runner_root(root, r["id"]) / "share"
    now = time.time()
    for i in range(3):
        (share / f"f{i}").mkdir(parents=True)
        os.utime(share / f"f{i}", (now - i,) * 2)
    tb.maintain(root, lambda: {r["uid"]: r}, run=lambda a, **k: subprocess.CompletedProcess(a, 0, "", ""),
                now=now + turn_farm.FARM_MIN_AGE_SECONDS + 60)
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
    assert got == [("worktree", "0f3c2a1e"),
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
    really = f"{cloud_runner.TURN_USERS_ROOT}/{cloud_runner.RUNNER_INSTANCE or 'default'}/agents/hal/agent/_"
    (session / ".git").write_text(f"gitdir: {really}/.git/worktrees/s-1\n")   # git follows links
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
    monkeypatch.setattr(cloud_runner, "turn_user_adoptions", lambda *a, **k: [("transcripts", "x"), ("dot", "")])
    monkeypatch.setattr(cloud_runner, "ATTACHMENT_DIR", tmp_path / "attachments")
    (tmp_path / "attachments" / T).mkdir(parents=True)
    assert cloud_runner._turn_user_attempt(T, ["claude"], tmp_path, {}, False) == tmp_path
    assert asked == [("adopt", "transcripts"), ("adopt", "dot"), ("adopt", "attachments"), ("spawn", None)]


def test_a_turn_that_could_not_run_as_its_own_user_is_counted(cloud_runner, tmp_path):
    def daemon():
        return cloud_runner.TurnUserRecord(tmp_path / "record.json")
    seen = daemon()
    assert seen.tally() == ""
    seen.note("by_design", T, "eva")
    for slug in ("hal", "ada", "hal"):
        seen.note("ran", T, slug)
    assert seen.failure_note() == ""
    seen.failed(T, "That runner has no home the broker knows.")
    assert "1 recent turn could not run as" in seen.failure_note()
    assert seen.failure_note(now=time.time() + 2 * 86400) == ""
    assert "1 recent turn could not run as" in daemon().failure_note()          # a release: still said
    later = daemon()
    later.failed(T, "again")                                                    # and added to
    assert "2 recent turns could not run as" in later.failure_note()
    assert later.tally() == "as their own user in the last day: ada 1, hal 2; as the runner by design: eva 1"
    assert later.tally(now=time.time() + 2 * 86400) == ""
    (tmp_path / "record.json").write_text('{"failures": [1, ["x"], null]}')
    assert daemon().failure_note() == ""                                        # an unreadable record is none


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


def test_an_adopted_session_is_swept_as_its_agent_and_not_by_the_runner(cloud_runner, monkeypatch, tmp_path, capsys):
    """Judging one takes git, which runs what a turn left in it. The agent's own sweep names the idle
    ones, and the disk does not fill with every conversation the box ever had."""
    turns, sessions = tmp_path / "turns", tmp_path / "work" / "sessions"
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "SCRATCH_ROOT", str(tmp_path / "scratch"))
    folder = turns / "dimagi" / "agents" / "ada" / "session" / "s-1"
    for d in (folder, sessions):
        d.mkdir(parents=True)
    (folder / "f").write_text("x" * 100)
    (sessions / "s-1").symlink_to(folder)
    old = time.time() - 30 * 86400
    for p in (folder / "f", folder):
        os.utime(p, (old, old))
    assert cloud_runner._scratch_candidates(time.time()) == []
    # In the agent's sandbox the folder itself is mounted there.
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "mounted"))
    monkeypatch.setattr(cloud_runner, "_another_process_of_mine", lambda *a: False)
    monkeypatch.setattr(cloud_runner, "_HOME_SWEEP", {"on": False, "sessions": []})
    (tmp_path / "mounted").mkdir()
    (sessions / "s-1").unlink()
    (folder.parent).rename(tmp_path / "mounted" / "sessions")
    fresh = tmp_path / "mounted" / "sessions" / "s-2"
    fresh.mkdir()
    assert cloud_runner.sweep_home_main() == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["sessions"] == ["s-1"]
    assert (tmp_path / "mounted" / "sessions" / "s-1" / "f").exists()    # the turn broker's to remove


def test_an_idle_chat_loses_its_link_unless_a_turn_was_given_it_since(tb, tmp_path):
    r = _runner(tmp_path)
    links = {}
    for name in ("s-1", "s-2"):
        dest = tb.adopt(tmp_path / "turns", r, "ada", "session", name, grant=_no_acl)
        links[name] = pathlib.Path(r["home"]) / "work" / "sessions" / name
        os.utime(dest, (time.time() - 9000,) * 2)
    began = time.time() - 60
    os.utime(links["s-2"])                                          # `cloud_runner._mark_used`
    assert turn_upkeep.let_go(tmp_path / "turns", r, "ada", ["s-1", "s-2", "../x", "none"], began) == ["s-1"]
    assert not links["s-1"].is_symlink() and links["s-2"].is_symlink()


def test_a_finished_turns_worktree_is_let_go_by_git_run_as_its_agent(cloud_runner, monkeypatch, tmp_path):
    turns, work = tmp_path / "turns", tmp_path / "work"
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(turns))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(work))
    monkeypatch.setattr(cloud_runner, "_git_out", lambda *a, **k: pytest.fail("the runner ran git there"))
    path, folder = work / "agents" / "ada" / "0f3c2a1e", turns / "dimagi" / "agents" / "ada" / "worktree" / "0f3c2a1e"
    path.parent.mkdir(parents=True)
    folder.mkdir(parents=True)
    (folder / ".git").write_text("gitdir: /x\n")
    path.symlink_to(folder)
    said, asked = {"kept": "it has uncommitted changes"}, []
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or said)
    assert not cloud_runner._release_agent_worktree(path) and path.is_symlink()
    said = {"kept": ""}
    assert cloud_runner._release_agent_worktree(path)
    assert not path.is_symlink() and folder.is_dir()
    assert asked[0] == ("git", {"slug": "ada", "cwd": str(path), "do": "release"})


def test_what_a_turn_adopts_follows_its_cwd(cloud_runner, tmp_path):
    home, work = tmp_path / "h", str(tmp_path / "h" / "work")
    got = cloud_runner.turn_user_adoptions("hal", home / "work" / "sessions" / "abc" / "sub",
                                           {"GOG_HOME": str(home / ".gog" / "hal")}, home=home, work_dir=work)
    assert [k for k, _n in got] == ["session", "transcripts", "gog", "connections"]
    assert got[0] == ("session", "abc")
    assert got[1] == ("transcripts", cloud_runner._encode_project_dir(home / "work" / "sessions" / "abc" / "sub"))
    with pytest.raises(OSError):                                    # the runner's own clone
        cloud_runner.turn_user_adoptions("hal", home / "agents" / "hal", {}, home=home, work_dir=work)
    with pytest.raises(OSError):
        cloud_runner.turn_user_adoptions("hal", home / "agents" / "eva", {}, home=home, work_dir=work)
    with pytest.raises(OSError):
        cloud_runner.turn_user_adoptions("hal", tmp_path / "elsewhere", {}, home=home, work_dir=work)


def test_whose_user_a_turn_runs_as_is_decided_by_what_it_is(cloud_runner, monkeypatch):
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    ran = cloud_runner._runs_as_own_user
    assert ran({"agent_slug": "hal"})
    monkeypatch.setattr(cloud_runner, "TURN_USERS", False)
    assert not ran({"agent_slug": "hal"})
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    assert not ran({}) and not ran({"agent_slug": "hal", "job": {"x": 1}})
    confined = next(iter(cloud_runner.CONFINED_PROFILES))
    assert not ran({"agent_slug": "hal", "caller_context": {"profile": confined}})
    monkeypatch.setattr(cloud_runner, "SENSITIVE_DATA_MODE", True)
    assert not ran({"agent_slug": "hal"})


@pytest.fixture
def own(cloud_runner, monkeypatch, tmp_path):
    """This thread is running a turn as agent `hal`'s own user."""
    monkeypatch.setattr(cloud_runner, "TURN_STATE_ROOT", pathlib.Path(tempfile.mkdtemp(dir="/tmp")) / "turns")
    monkeypatch.setattr(cloud_runner, "TURN_USER_RECORD", cloud_runner.TurnUserRecord(tmp_path / "record.json"))
    monkeypatch.setattr(cloud_runner, "TURN_BROKER_PATIENCE", 0.0)
    env = {"relay_turn": T, "relay_slug": "hal", "own_user": True}
    for k, v in env.items():
        setattr(cloud_runner._TURN_ENV, k, v)
    yield cloud_runner
    for k in env:
        setattr(cloud_runner._TURN_ENV, k, "")


@pytest.mark.parametrize("start", ["cli", "acp"])
def test_a_turn_its_own_user_cannot_run_does_not_run(own, monkeypatch, tmp_path, start):
    """Never as the runner, whose user holds the box's vault key, by either way of starting a CLI."""
    monkeypatch.setattr(own.subprocess, "Popen", lambda *a, **k: pytest.fail("started as the runner"))
    monkeypatch.setattr(own, "_turn_user_attempt", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    asked = []
    monkeypatch.setattr(own, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or {"ok": True})
    with pytest.raises(own.TurnUserError, match="hal's own user"):
        if start == "cli":
            own._spawn_cli(T, ["claude"], tmp_path, {}, tmp_path / "err")
        else:
            own._acp_spawn_for(T)(["claude"], cwd=tmp_path, env={})
    assert asked == [("clear", {"turn": T})]                          # nothing it started lives on
    assert f"{T[:8]}: no" in own.TURN_USER_RECORD.failure_note()
    own._TURN_ENV.relay_turn = ""                                     # nor when there is no relay at all
    with pytest.raises(own.TurnUserError):
        own._spawn_cli(T, ["claude"], tmp_path, {}, tmp_path / "err")


def test_a_relay_that_never_starts_is_stopped_and_the_turn_fails(own, monkeypatch, tmp_path):
    monkeypatch.setattr(own, "RELAY_START_TIMEOUT", 0.3)
    silent = tmp_path / "broker-attempt"
    silent.mkdir()                                     # no host.json the runner can read, ever
    monkeypatch.setattr(own, "_turn_user_attempt", lambda *a, **k: silent)
    asked = []
    monkeypatch.setattr(own, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or {"ok": True})
    with pytest.raises(own.TurnUserError):
        own.RelayProc.spawn(T, ["claude"], cwd=tmp_path, env={}, stdin=False, executor="acp")
    assert asked == [("clear", {"turn": T})]


def test_a_broker_being_replaced_is_waited_for_and_a_refusal_is_not(own, monkeypatch):
    answers = [own.TurnBrokerAway("gone"), own.TurnBrokerAway("old"), {"ok": True}]

    def broker(op, body=b"", **f):
        got = answers.pop(0)
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(own, "_turn_broker", broker)
    monkeypatch.setattr(own.time, "sleep", lambda s: None)
    monkeypatch.setattr(own, "TURN_BROKER_PATIENCE", 30.0)
    assert own._ask_turn_broker("adopt") == {"ok": True}
    answers[:] = [OSError("refused"), {"ok": True}]
    with pytest.raises(OSError, match="refused"):
        own._ask_turn_broker("adopt")


def test_no_broker_and_an_old_one_are_both_away(cloud_runner, monkeypatch, tmp_path):
    import socket  # noqa: PLC0415
    import threading  # noqa: PLC0415
    path = pathlib.Path(tempfile.mkdtemp(dir="/tmp")) / "s"
    monkeypatch.setattr(cloud_runner, "TURN_BROKER_SOCKET", str(path))
    with pytest.raises(cloud_runner.TurnBrokerAway):
        cloud_runner._turn_broker("git")
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(path))
    srv.listen()

    def old():
        for text in ("That isn't something the turn broker does.", "That isn't an agent's name."):
            conn, _ = srv.accept()
            conn.recv(4096)
            conn.sendall(json.dumps({"error": text}).encode() + b"\n")
            conn.close()
    threading.Thread(target=old, daemon=True).start()
    with pytest.raises(cloud_runner.TurnBrokerAway):
        cloud_runner._turn_broker("git")
    with pytest.raises(OSError) as refused:
        cloud_runner._turn_broker("git")
    assert not isinstance(refused.value, cloud_runner.TurnBrokerAway)
    srv.close()


# ── whose folder a turn is given ─────────────────────────────────────────────

@pytest.fixture
def box(cloud_runner, monkeypatch, tmp_path):
    """Agent hal's clone here, and what the runner asked the turn broker for."""
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(tmp_path / "agents"))
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path / "turns"))
    _git("init", "-q", "-b", "main", str(tmp_path / "agents" / "hal"))
    _git("-C", str(tmp_path / "agents" / "hal"), "commit", "-q", "--allow-empty", "-m", "start")
    for name in ("_ensure_agent_clone", "_refresh_agent_plugin"):
        monkeypatch.setattr(cloud_runner, name, lambda *a, **k: None)
    monkeypatch.setattr(cloud_runner, "_fetch_clone", lambda *a, **k: True)
    monkeypatch.setattr(cloud_runner, "_clone_refresh_env", lambda slug, env: env)
    cloud_runner.asked = []

    def broker(op, body=b"", **f):
        cloud_runner.asked.append((op, f.get("kind") or f.get("do")))
        if op == "adopt":
            link = tmp_path / "work" / {"session": "sessions", "worktree": "agents/hal"}[f["kind"]] / f["name"]
            dest = tmp_path / "turns" / f["kind"] / f["name"]
            dest.mkdir(parents=True, exist_ok=True)
            link.parent.mkdir(parents=True, exist_ok=True)
            if not link.is_symlink():
                link.symlink_to(dest)
        return {"ok": True, "folder": "made", "commit": "a" * 40}
    monkeypatch.setattr(cloud_runner, "_turn_broker", broker)
    yield cloud_runner
    cloud_runner._TURN_ENV.own_user = False


def test_a_turn_of_the_agents_own_user_gets_a_folder_the_runner_runs_no_git_in(box, monkeypatch, tmp_path):
    monkeypatch.setattr(box, "_ensure_session_worktree", lambda *a, **k: pytest.fail("the runner's git"))
    box._TURN_ENV.own_user = True
    turn = {"agent_slug": "hal", "chat_session_id": "s-1"}
    monkeypatch.setattr(box, "_chat_session_id", lambda t: t.get("chat_session_id") or "")
    assert box._turn_cwd(turn, T) == tmp_path / "work" / "sessions" / "s-1"
    assert box._turn_cwd({"agent_slug": "hal"}, T) == tmp_path / "work" / "agents" / "hal" / T[:8]
    assert box.asked == [("adopt", "session"), ("git", "prepare"), ("adopt", "worktree"), ("git", "prepare")]
    monkeypatch.setattr(box, "_turn_broker", lambda *a, **k: (_ for _ in ()).throw(OSError("full")))
    with pytest.raises(box.TurnUserError, match="full"):              # never the shared clone instead
        box._turn_cwd({"agent_slug": "hal"}, T)


def test_a_turn_the_runner_runs_never_works_in_the_agents_own_folder(box, monkeypatch, tmp_path):
    monkeypatch.setattr(box, "_chat_session_id", lambda t: "s-1")
    turn = {"agent_slug": "hal"}
    assert box._turn_cwd(turn, T).name == "s-1"                      # nobody's yet: its own
    shutil.rmtree(tmp_path / "work" / "sessions" / "s-1")
    _git("-C", str(tmp_path / "agents" / "hal"), "worktree", "prune")
    box._turn_broker("adopt", kind="session", name="s-1")
    got = box._turn_cwd(turn, T)
    assert got.name == "s-1-r" and (got / ".git").exists() and not got.is_symlink()
    assert not list((tmp_path / "turns" / "session" / "s-1").iterdir())


# ── the runner's own clone, on a machine whose agents had one between them ───

def test_the_runner_takes_a_clone_of_its_own_and_only_the_commits(cloud_runner, monkeypatch, tmp_path):
    agents, theirs = tmp_path / "agents", tmp_path / "turns" / "dimagi" / "agents" / "hal" / "agent" / "_"
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(agents))
    monkeypatch.setattr(cloud_runner, "WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path / "turns"))
    origin, link = tmp_path / "origin", agents / "hal"
    _git("init", "-q", "-b", "main", str(origin))
    for n in ("one", "two"):
        (origin / "f").write_text(n)
        _git("-C", str(origin), "add", "f")
        _git("-C", str(origin), "commit", "-q", "-m", n)
    theirs.parent.mkdir(parents=True)
    _git("clone", "-q", "--depth", "1", f"file://{origin}", str(theirs))
    agents.mkdir()
    link.symlink_to(theirs)
    trap = f"touch {tmp_path}/ran"
    kept, gone = tmp_path / "work" / "sessions" / "s-1", tmp_path / "work" / "agents" / "hal" / "0f3c2a1e"
    for folder in (kept, gone):
        folder.parent.mkdir(parents=True)
        _git("-C", str(link), "worktree", "add", "-q", "--detach", str(folder))
    (kept / "f").write_text("unsaved")
    # What a turn could leave for git to run, and commits of its own on its `main`.
    (theirs / "loose").write_text("x")
    _git("-C", str(theirs), "commit", "-q", "--allow-empty", "-m", "the turn's own")
    _git("-C", str(theirs), "config", "remote.origin.url", "https://github.com/dimagi/hal.git")
    _git("-C", str(theirs), "config", "core.fsmonitor", trap)
    _git("-C", str(theirs), "config", "uploadpack.packObjectsHook", trap)
    (theirs / ".git" / "hooks" / "post-checkout").write_text(f"#!/bin/sh\n{trap}\n")
    (theirs / ".git" / "hooks" / "post-checkout").chmod(0o755)

    assert cloud_runner.take_back_agent_clones() == ["hal"]
    assert not link.is_symlink() and (link / "f").read_text() == "two" and not (link / "loose").exists()
    log = cloud_runner._git_out("-C", str(link), "log", "--format=%s")
    assert log.split() == ["two"]
    assert cloud_runner._git_out("-C", str(link), "remote", "get-url", "origin").strip().endswith("dimagi/hal.git")
    assert not (tmp_path / "ran").exists()
    assert theirs.is_dir()                                            # the agent's turns keep theirs
    assert cloud_runner._git_out("-C", str(kept), "status", "--porcelain").strip() == "M f"
    assert cloud_runner._git_out("-C", str(gone), "status", "--porcelain") == ""
    assert cloud_runner.take_back_agent_clones() == []


def test_a_clone_that_is_not_githubs_is_made_again_not_copied(cloud_runner, monkeypatch, tmp_path):
    agents, theirs = tmp_path / "agents", tmp_path / "turns" / "x"
    monkeypatch.setattr(cloud_runner, "AGENT_ROOT", str(agents))
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path / "turns"))
    agents.mkdir()
    _git("init", "-q", str(theirs))
    _git("-C", str(theirs), "config", "remote.origin.url", "ext::sh -c true")
    (agents / "hal").symlink_to(theirs)
    assert cloud_runner.take_back_agent_clones() == ["hal"]
    assert not list(agents.iterdir()) and theirs.is_dir()


def test_a_conversations_record_never_lands_through_a_link(cloud_runner, tmp_path):
    mine, there = tmp_path / "mine", tmp_path / "t" / "s.jsonl"
    mine.write_text("keep")
    there.parent.mkdir()
    there.symlink_to(mine)
    cloud_runner._place_transcript(there, b"new")
    assert mine.read_text() == "keep" and there.read_text() == "new" and not there.is_symlink()
    there.unlink()
    there.symlink_to(mine)
    with pytest.raises(OSError):
        cloud_runner._read_plain(there)


def test_the_box_turns_turn_users_on_per_runner(cloud_runner):
    [u] = cloud_runner.parse_runners("tree:dimagi", workspace="dimagi", box="b")
    box = {"RUNNER_NAME": "b", "RUNNER_WORKSPACE": "dimagi"}
    assert "RUNNER_TURN_USERS" not in cloud_runner.runner_env(u, [u], box, uid=2001)
    env = cloud_runner.runner_env(u, [u], {**box, "RUNNER_TURN_USERS": "1"}, uid=2001)
    assert env["RUNNER_TURN_USERS"] == "1"


def test_the_self_check_fails_plainly_for_a_runner_it_does_not_know(monkeypatch, capsys):
    monkeypatch.setattr(turn_self_check, "load_runners", lambda path=None: {})
    assert turn_self_check.self_check("nobody") == 1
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
        while True:   # its file is there a moment before it listens
            try:
                s.connect(str(attempt / "in.sock"))
                break
            except ConnectionRefusedError:
                assert time.monotonic() < deadline
                time.sleep(0.05)
        s.sendall(b"ping\n\x00close\n")
        s.close()
        assert host.wait(timeout=20) == 0
    finally:
        if host.poll() is None:
            host.kill()
    assert (attempt / "exit.json").stat().st_mode & 0o777 == 0o660
    assert "o\techo:ping" in (attempt / "wire.log").read_text()
    assert not (attempt / "env.json").exists()


def test_a_turn_with_no_agent_is_counted_as_the_runners(cloud_runner, monkeypatch, tmp_path):
    record = cloud_runner.TurnUserRecord(tmp_path / "record.json")
    monkeypatch.setattr(cloud_runner, "TURN_USER_RECORD", record)
    monkeypatch.setattr(cloud_runner, "_cli_refusal", lambda turn: "not here")      # it goes no further
    monkeypatch.setattr(cloud_runner, "_post_finish", lambda *a, **k: None)
    for on in (False, True):
        monkeypatch.setattr(cloud_runner, "TURN_USERS", on)
        cloud_runner._run_turn("r", {"id": T, "project": "some-repo"})
    assert record.tally() == f"as the runner by design: {cloud_runner.NO_AGENT} 1"


def test_opening_files_to_the_other_user_follows_no_link(cloud_runner, monkeypatch, tmp_path):
    """The folder swapped for a link while it is walked, too."""
    tree, outside = tmp_path / "t", tmp_path / "outside"
    (tree / "sub").mkdir(parents=True)
    outside.mkdir()
    for f in (tree / "sub" / "f", outside / "f"):
        f.write_text("x")
        f.chmod(0o600)
    (tree / "link").symlink_to(outside / "f")
    real = os.chmod

    def chmod(path, mode, **kw):
        real(path, mode, **kw)
        if not (tree / "sub").is_symlink():
            (tree / "sub").rename(tmp_path / "was-sub")
            (tree / "sub").symlink_to(outside)
    monkeypatch.setattr(cloud_runner.os, "chmod", chmod)
    cloud_runner.open_to_runner(tree)
    assert (outside / "f").stat().st_mode & 0o777 == 0o600
