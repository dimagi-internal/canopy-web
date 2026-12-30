"""The root turn broker (turn_broker.py) and the runner's half of a turn run as its agent's own user."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading

import pytest
import turn_upkeep
from turn_broker_fakes import a_runner, a_session, fake_host

EC2 = pathlib.Path(__file__).resolve().parent.parent
T = "0f3c2a1e-1111-4222-8333-444455556666"
SPAWN = {"op": "spawn", "turn": T, "slug": "ada", "argv": ["claude", "-p"], "cwd": "/x", "stdin": True, "size": 2}


@pytest.fixture
def tb():
    spec = importlib.util.spec_from_file_location("turn_broker", EC2 / "turn_broker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── requests ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("req", [{"op": "status"}, SPAWN, {"op": "clear", "turn": T},
                                 {"op": "git", "slug": "ada", "cwd": "/x", "do": "prepare"},
                                 {"op": "signal", "turn": T, "attempt": 1, "sig": "TERM"}])
def test_good_requests_pass(tb, req):
    assert tb.validate_request(req) == req


@pytest.mark.parametrize("req", [
    {}, None, {"op": "exec"}, {"op": "spawn"}, {**SPAWN, "user": "root"}, {**SPAWN, "uid": 0},
    {**SPAWN, "slug": "../etc"}, {**SPAWN, "slug": "Ada"}, {**SPAWN, "turn": "../x"},
    {**SPAWN, "argv": []}, {**SPAWN, "argv": "claude"}, {**SPAWN, "argv": ["a\0b"]},
    {**SPAWN, "stdin": "yes"}, {**SPAWN, "size": -1}, {**SPAWN, "size": 10**9},
    {"op": "signal", "turn": T, "attempt": 1, "sig": "HUP"},
    {"op": "signal", "turn": T, "attempt": 0, "sig": "TERM"},
], ids=str)
def test_bad_requests_refused(tb, req):
    with pytest.raises(tb.Refused):
        tb.validate_request(req)


@pytest.mark.parametrize("body", [b"[]", b"{", b'{"A": 1}', b'{"a b": "x"}', b'{"A": "x\\u0000"}'])
def test_an_environment_is_names_and_strings(tb, body):
    with pytest.raises(tb.Refused):
        tb.parse_env(body)


def test_turn_user_names_fit_linux(tb):
    assert tb.turn_user("dimagi", "ada") == "ct-dimagi-ada"
    long = tb.turn_user("marshellis", "a-very-long-agent-name-indeed")
    assert len(long) <= 32 and long.startswith("ct-")
    assert long == tb.turn_user("marshellis", "a-very-long-agent-name-indeed")
    assert long != tb.turn_user("marshellis", "a-very-long-agent-name-indeedx")


def test_the_relay_unit_hides_the_brokers_and_has_no_privileges(tb):
    argv = tb.relay_argv("canopy-turn-x-1", "ct-dimagi-ada", pathlib.Path("/var/lib/canopy-turns/dimagi/home/ada"),
                         pathlib.Path("/var/lib/canopy-turns/dimagi/turns/x/attempt-1"))
    assert argv[0] == "systemd-run" and "--uid=ct-dimagi-ada" in argv and "--gid=ct-dimagi-ada" in argv
    props = [a.split("=", 1)[1] for a in argv if a.startswith("--property=")]
    assert "NoNewPrivileges=yes" in props and "ProtectHome=tmpfs" in props
    assert "OOMPolicy=continue" in props, "the kernel ending one process would stop the whole turn"
    hidden = next(p for p in props if p.startswith("InaccessiblePaths="))
    for path in ("/run/canopy-kms", "/run/canopy-jobs", "/run/canopy-turns", "/etc/canopy-runner"):
        assert path in hidden
    # The AWS broker answers a turn user itself (aws_broker.turn_caller), so its socket stays visible.
    assert "/run/canopy-aws" not in hidden
    # The environment never rides on the unit: any local user can read a unit's properties.
    assert not any(a.startswith("--setenv=") and not a.startswith("--setenv=HOME=") for a in argv)
    assert argv[-4:] == ["/usr/bin/python3", tb.RELAY, "--turn-host",
                         "/var/lib/canopy-turns/dimagi/turns/x/attempt-1"]


# ── the daemon, over a real socket ────────────────────────────────────────────

class _Box:
    def __init__(self, tb, root: pathlib.Path, runner_uid: int):
        self.calls: list = []
        # A short path (a unix socket's is capped near 104 bytes), in a folder of our own.
        self.dir = tempfile.mkdtemp(prefix="tb-", dir="/tmp")
        sock = os.path.join(self.dir, "s")
        self.sock = sock
        tb.plugin_share = lambda *a, **k: []
        self.broker = tb.TurnBroker(root / "turns", fake_host(tb, calls=self.calls))
        self.runner = a_runner(root)
        self.cwd = a_session(tb, self.broker.root, self.runner)
        # The kernel's answer (SO_PEERCRED, Linux only): this process.
        self.server = tb.TurnServer(sock, self.broker, runners=lambda: {runner_uid: self.runner},
                                    uid_of=lambda conn: os.getuid())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ask(self, req: dict, body: bytes = b"") -> dict:
        c = socket.socket(socket.AF_UNIX)
        c.connect(self.sock)
        c.sendall(json.dumps(req).encode() + b"\n" + body)
        buf = b""
        while b"\n" not in buf:
            chunk = c.recv(65536)
            if not chunk:
                break
            buf += chunk
        c.close()
        return json.loads(buf)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def box(tb, tmp_path):
    b = _Box(tb, tmp_path / "box", os.getuid())
    yield b
    b.close()


def test_a_caller_that_is_not_a_runner_gets_nothing(tb, tmp_path):
    b = _Box(tb, tmp_path / "r", os.getuid() + 1)
    try:
        assert "not a runner" in b.ask({"op": "status"})["error"]
    finally:
        b.close()


def test_spawn_runs_the_agents_folder_only(box, tmp_path):
    body = b'{"A": "1"}'
    reply = box.ask({**SPAWN, "cwd": str(tmp_path), "size": len(body)}, body)
    assert "own agent" in reply["error"]
    assert not any(c and c[0] == "systemd-run" for c in box.calls)


def test_spawn_writes_the_attempt_and_starts_the_relay_as_the_agent(tb, box, tmp_path):
    body = json.dumps({"SECRET": "s3", "PATH": "/usr/bin"}).encode()
    ask = {**SPAWN, "cwd": box.cwd, "size": len(body)}
    reply = box.ask(ask, body)
    assert reply["ok"] and reply["user"] == "ct-dimagi-ada" and reply["unit"] == f"canopy-turn-{T}-1"
    attempt = pathlib.Path(reply["attempt"])
    assert attempt == tb.turn_dir(box.broker.root, "dimagi", T) / "attempt-1"
    env = attempt / "env.json"
    assert json.loads(env.read_text())["SECRET"] == "s3" and (env.stat().st_mode & 0o777) == 0o600
    spec = json.loads((attempt / "spawn.json").read_text())
    assert spec == {"argv": ["claude", "-p"], "cwd": box.cwd, "stdin": True, "turn_user": True}
    run = next(c for c in box.calls if c[0] == "systemd-run")
    assert "--uid=ct-dimagi-ada" in run and "SECRET" not in " ".join(run)
    # The runner reads the turn's folder through an ACL, never a group; the turn gets it once it is whole.
    given = ["give", str(attempt), os.getuid()]
    assert box.calls.index(["open_to", str(attempt), "cu-dimagi"]) < box.calls.index(given)
    # A second attempt is its own folder and unit.
    assert box.ask(ask, body)["unit"] == f"canopy-turn-{T}-2"


def test_root_notes_whose_turn_it_is_and_its_chat(tb, box):
    """What the AWS broker opens a chat's secrets by, out of reach of the runner and the turn."""
    import broker_base

    chat = "b0ab46b4-4f83-4943-b7ba-86592e51cc96"
    for env, noted in (({"CANOPY_CHAT_SESSION": chat}, chat), ({}, ""), ({"CANOPY_CHAT_SESSION": "../x"}, "")):
        body = json.dumps(env).encode()
        attempt = pathlib.Path(box.ask({**SPAWN, "cwd": box.cwd, "size": len(body)}, body)["attempt"])
        assert broker_base.read_turn_note(attempt.parent) == ("ada", noted)
        assert (attempt.parent / broker_base.TURN_NOTE).stat().st_mode & 0o777 == 0o600


def test_a_turns_folder_stays_roots_so_nothing_in_it_can_be_swapped(tb, box):
    """The turn's user and the runner could both rename an attempt, or the copies mounted from it."""
    made = []
    folder = box.broker.host.folder
    box.broker.host.folder = lambda path, uid, gid, mode: (made.append((str(path), uid)), folder(path, uid, gid, mode))
    caller = pathlib.Path(box.runner["home"]) / ".canopy" / "caller" / "t.json"
    caller.parent.mkdir(parents=True)
    caller.write_text("{}")
    copied = []
    tb.snapshot_files = lambda paths, runner, files, *a, **k: copied.append(files) or []
    body = json.dumps({"CANOPY_CALLER": str(caller)}).encode()
    reply = box.ask({**SPAWN, "cwd": box.cwd, "size": len(body)}, body)
    attempt = pathlib.Path(reply["attempt"])
    assert (str(attempt.parent), 0) in made and (str(attempt), 0) in made
    assert copied == [attempt.parent / "files-1"], "beside the attempt, not in it"


def test_two_agents_turns_start_at_once_and_one_agents_in_turn():
    locks = turn_upkeep._Locks()
    with locks.of("dimagi", "ada"):
        assert locks.of("dimagi", "eva").acquire(blocking=False)
        assert locks.of("marshellis", "ada").acquire(blocking=False)
        assert not locks.of("dimagi", "ada").acquire(blocking=False)


def test_a_turn_its_runner_stopped_waiting_for_is_not_started(tb, box, monkeypatch):
    # Nobody would read it.
    made, hung_up = threading.Event(), threading.Event()

    def slow(*a, **k):
        made.set()
        hung_up.wait(10)
        return []
    monkeypatch.setattr(tb, "plugin_share", slow)
    c = socket.socket(socket.AF_UNIX)
    c.connect(box.sock)
    c.sendall(json.dumps({**SPAWN, "cwd": box.cwd, "size": 2}).encode() + b"\n{}")
    assert made.wait(10)
    c.close()
    hung_up.set()
    # The next request is answered once this one has let go of the lock.
    assert box.ask({**SPAWN, "turn": T.replace("0f3c", "1f3c"), "cwd": box.cwd, "size": 2}, b"{}")["ok"]
    attempt = tb.turn_dir(box.broker.root, "dimagi", T) / "attempt-1"
    for _ in range(100):
        if (attempt / "spawn.json").exists() and not (attempt / "env.json").exists():
            break
        threading.Event().wait(0.05)
    assert not (attempt / "env.json").exists()
    started = [a for c in box.calls if c[0] == "systemd-run" for a in c if a.startswith("--unit=")]
    assert len(started) == 1 and "1f3c" in started[0]


def test_the_runner_waits_longer_for_a_start_than_for_a_signal(cloud_runner):
    # A first adopt sets an ACL on a whole clone; giving up runs the turn as the runner.
    assert min(cloud_runner.TURN_BROKER_WAIT[op] for op in ("spawn", "adopt")) >= 120


def test_signal_and_clear_reach_only_this_runners_turn(tb, box):
    assert "isn't this runner's" in box.ask({"op": "signal", "turn": T, "attempt": 1, "sig": "KILL"})["error"]
    box.ask({**SPAWN, "cwd": box.cwd, "size": 2}, b"{}")
    assert box.ask({"op": "signal", "turn": T, "attempt": 1, "sig": "TERM"})["ok"]
    assert ["systemctl", "kill", "--signal=TERM", "--kill-whom=main", f"canopy-turn-{T}-1"] in box.calls
    assert box.ask({"op": "clear", "turn": T})["ok"]
    assert not tb.turn_dir(box.broker.root, "dimagi", T).exists()


# ── the runner's half ─────────────────────────────────────────────────────────

def test_the_relay_takes_its_environment_from_a_file_and_removes_it(cloud_runner, tmp_path):
    attempt = pathlib.Path(tempfile.mkdtemp(prefix="ta-", dir="/tmp"))
    try:
        script = attempt / "show.py"
        script.write_text("import os, json; print(json.dumps({'s': os.environ.get('SECRET'), "
                          "'leak': os.environ.get('RUNNER_ONLY')}))")
        (attempt / "spawn.json").write_text(json.dumps(
            {"argv": [sys.executable, str(script)], "cwd": str(attempt), "stdin": False, "turn_user": True}))
        (attempt / "env.json").write_text(json.dumps({"SECRET": "s3", "PATH": os.environ.get("PATH", "")}))
        os.environ["RUNNER_ONLY"] = "x"
        # The relay is a process of its own: it moves into the attempt's folder and takes
        # over signals. Run in-process here, both must be put back, or every later test on
        # this worker starts in a deleted folder.
        cwd = os.getcwd()
        handlers = {sig: signal.getsignal(sig)
                    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGUSR1, signal.SIGTERM)}
        try:
            assert cloud_runner.turn_host_main(str(attempt)) == 0
        finally:
            os.environ.pop("RUNNER_ONLY", None)
            os.chdir(cwd)
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        assert not (attempt / "env.json").exists()
        out = (attempt / "wire.log").read_text().split("\t", 1)[1]
        assert json.loads(out) == {"s": "s3", "leak": None}
    finally:
        shutil.rmtree(attempt, ignore_errors=True)


def test_turn_users_off_by_default(cloud_runner):
    assert cloud_runner.TURN_USERS is False


def test_a_turn_user_attempt_is_signalled_through_the_broker(cloud_runner, monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or {"ok": True})
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path))
    d = tmp_path / T / "attempt-2"
    d.mkdir(parents=True)
    proc = cloud_runner.RelayProc(d, {"child_pid": 999999, "host_pid": 999998})
    monkeypatch.setattr(proc, "poll", lambda: None)
    proc.terminate()
    proc.kill()
    assert asked == [("signal", {"turn": T, "attempt": 2, "sig": "TERM"}),
                     ("signal", {"turn": T, "attempt": 2, "sig": "KILL"})]


# What a turn leaves in its own attempt is that turn's word: none of it may reach the runner's files
# or another process.

@pytest.fixture
def attempt(cloud_runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cloud_runner, "TURN_USERS_ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(cloud_runner, "TURN_STATE_ROOT", tmp_path / "state")
    (tmp_path / "state" / T).mkdir(parents=True)
    d = tmp_path / "root" / "dimagi" / "turns" / T / "attempt-1"
    d.mkdir(parents=True)
    return d


def test_the_runner_reads_only_the_attempts_own_plain_files(cloud_runner, monkeypatch, attempt, tmp_path):
    private = tmp_path / "runners-own"
    private.write_text(json.dumps({"code": 0, "child_pid": 5, "secret": "s3"}) + "\n")
    files = cloud_runner._Attempt(attempt)
    for name in ("stderr.log", "host.json", "exit.json", "wire.log"):
        (attempt / name).symlink_to(private)
    assert files.tail("stderr.log") == "" and files.json("host.json") == {} and files.exit_code() is None
    assert cloud_runner._wire_scan(attempt)["size"] == 0
    with pytest.raises(OSError):
        files.open("wire.log")
    os.mkfifo(attempt / "pack.json")   # nobody writes to it: a plain open would wait for ever
    with pytest.raises(OSError):
        files.open("pack.json")
    (attempt / "real").write_text("mine")
    assert files.tail("real") == "mine"
    monkeypatch.setattr(cloud_runner._Attempt, "uid", lambda self: os.getuid() + 1)   # someone else's file
    assert files.tail("real") == ""


def test_a_pid_the_turn_names_is_never_signalled(cloud_runner, monkeypatch, attempt):
    asked = []
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or {"ok": True})
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        (attempt / "host.json").write_text(json.dumps({"child_pid": bystander.pid, "host_pid": bystander.pid}))
        # `turn_user` left out, as a turn could: whose attempt it is comes from where it is.
        (attempt / "spawn.json").write_text(json.dumps({"stdin": False}))
        proc = cloud_runner.RelayProc.attach(attempt)
        assert proc.turn_user and proc.poll() == 255
        assert bystander.poll() is None
        assert asked == [("signal", {"turn": T, "attempt": 1, "sig": "KILL"})]
    finally:
        bystander.kill()
        bystander.wait()


@pytest.mark.parametrize("junk", [{"child_pid": "x", "host_pid": []}, {"child_pid": 1e400}, [1]])
def test_state_that_is_not_state_ends_the_turn_rather_than_the_reader(cloud_runner, monkeypatch, attempt, junk):
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: {"ok": True})
    (attempt / "host.json").write_text(json.dumps(junk))
    (attempt / "exit.json").write_text('{"code": "soon"}')
    assert cloud_runner.RelayProc.attach(attempt).poll() == 255


def test_progress_is_kept_where_the_turn_cannot_write(cloud_runner, attempt, tmp_path):
    files = cloud_runner._Attempt(attempt)
    (attempt / "progress.json").write_text(json.dumps({"emitted_offset": 3}))   # an older daemon's
    assert files.progress() == {"emitted_offset": 3}
    files.write_progress({"emitted_offset": 7})
    assert files.progress() == {"emitted_offset": 7}
    assert json.loads((attempt / "progress.json").read_text()) == {"emitted_offset": 3}


def test_what_the_runner_says_to_a_turn_reaches_only_that_turns_socket(cloud_runner, monkeypatch, attempt):
    d = pathlib.Path(tempfile.mkdtemp(prefix="tb-", dir="/tmp"))
    try:
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(d / "other"))
        server.listen()
        (attempt / "in.sock").symlink_to(d / "other")
        monkeypatch.setattr(cloud_runner, "RELAY_START_TIMEOUT", 0.2)
        proc = cloud_runner.RelayProc(attempt, {}, stdin=True)
        monkeypatch.setattr(proc, "poll", lambda: None)
        monkeypatch.setattr(cloud_runner, "_peer_uid", lambda sock: os.getuid() + 1)
        with pytest.raises(BrokenPipeError):
            proc.stdin.write("a prompt")
        server.settimeout(5)
        assert server.accept()[0].recv(100) == b""
        server.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_the_turn_broker_is_installed_only_where_turned_on(cloud_runner):
    ran = []

    def run(argv, **_kw):
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert cloud_runner.install_turn_broker({}, run=run) is False
    assert ran == [["systemctl", "disable", "--now", "canopy-turn-broker.service"]]


def test_an_option_it_does_not_know_never_starts_a_second_broker(tb, monkeypatch):
    """A second one would take the first one's socket: a unit of an older release still passes one."""
    monkeypatch.setattr(tb.os, "geteuid", lambda: 0)
    served = []
    monkeypatch.setattr(tb, "serve", lambda: served.append(1))
    for argv in (["--self-check-due"], ["--release", "dimagi"]):
        with pytest.raises(SystemExit, match="usage"):
            tb.main(argv)
    assert not served
    tb.main([])
    assert served
