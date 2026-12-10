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
        me = os.getuid(), os.getgid()

        def run(argv, **_kw):
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")
        self.server = tb.TurnBroker(sock, root=root, run=run,
                                    runners=lambda: {runner_uid: {"id": "dimagi", "user": "cu-dimagi"}},
                                    # The kernel's answer (SO_PEERCRED, Linux only): this process.
                                    uid_of=lambda conn: os.getuid(),
                                    ensure=lambda user, home, run: me,
                                    grant=lambda path, user, run: self.calls.append(["grant", str(path), user]),
                                    mkdir=lambda d, uid, gid, mode: (d.mkdir(parents=True, exist_ok=True),
                                                                     os.chmod(d, mode)))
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
    b = _Box(tb, tmp_path / "turns-root", os.getuid())
    yield b
    b.close()


def test_a_caller_that_is_not_a_runner_gets_nothing(tb, tmp_path):
    b = _Box(tb, tmp_path / "r", os.getuid() + 1)
    try:
        assert "not a runner" in b.ask({"op": "status"})["error"]
    finally:
        b.close()


def test_spawn_runs_the_agents_folder_only(tb, box, tmp_path):
    body = b'{"A": "1"}'
    reply = box.ask({**SPAWN, "cwd": str(tmp_path), "size": len(body)}, body)
    assert "own folder" in reply["error"]
    assert not any(c and c[0] == "systemd-run" for c in box.calls)


def test_spawn_writes_the_attempt_and_starts_the_relay_as_the_agent(tb, box, tmp_path):
    home = tb.turn_home(box.server.root, "dimagi", "ada")
    (home / "work").mkdir(parents=True)
    body = json.dumps({"SECRET": "s3", "PATH": "/usr/bin"}).encode()
    reply = box.ask({**SPAWN, "cwd": str(home / "work"), "size": len(body)}, body)
    assert reply["ok"] and reply["user"] == "ct-dimagi-ada" and reply["unit"] == f"canopy-turn-{T}-1"
    attempt = pathlib.Path(reply["attempt"])
    assert attempt == tb.turn_dir(box.server.root, "dimagi", T) / "attempt-1"
    env = attempt / "env.json"
    assert json.loads(env.read_text())["SECRET"] == "s3" and (env.stat().st_mode & 0o777) == 0o600
    spec = json.loads((attempt / "spawn.json").read_text())
    assert spec == {"argv": ["claude", "-p"], "cwd": str(home / "work"), "stdin": True, "turn_user": True}
    run = next(c for c in box.calls if c[0] == "systemd-run")
    assert "--uid=ct-dimagi-ada" in run and "SECRET" not in " ".join(run)
    # The runner reads the turn's folders through an ACL, never a group.
    assert ["grant", str(attempt), "cu-dimagi"] in box.calls
    # A second attempt is its own folder and unit.
    assert box.ask({**SPAWN, "cwd": str(home / "work"), "size": len(body)}, body)["unit"] == f"canopy-turn-{T}-2"


def test_signal_and_clear_reach_only_this_runners_turn(tb, box):
    assert "isn't this runner's" in box.ask({"op": "signal", "turn": T, "attempt": 1, "sig": "KILL"})["error"]
    home = tb.turn_home(box.server.root, "dimagi", "ada")
    home.mkdir(parents=True)
    box.ask({**SPAWN, "cwd": str(home), "size": 2}, b"{}")
    assert box.ask({"op": "signal", "turn": T, "attempt": 1, "sig": "TERM"})["ok"]
    assert ["systemctl", "kill", "--signal=TERM", "--kill-whom=main", f"canopy-turn-{T}-1"] in box.calls
    assert box.ask({"op": "clear", "turn": T})["ok"]
    assert not tb.turn_dir(box.server.root, "dimagi", T).exists()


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


def test_a_refused_spawn_runs_the_turn_as_before(cloud_runner, monkeypatch, tmp_path):
    """Turning the flag on never stops a turn: a broker that refuses falls back to the daemon's child."""
    monkeypatch.setattr(cloud_runner, "TURN_USERS", True)
    monkeypatch.setattr(cloud_runner, "TURN_STATE_ROOT", pathlib.Path(tempfile.mkdtemp(dir="/tmp")) / "turns")

    def refuse(op, body=b"", **fields):
        raise OSError("A turn runs inside its agent's own folder.")
    monkeypatch.setattr(cloud_runner, "_turn_broker", refuse)
    cloud_runner._TURN_ENV.relay_turn = T
    cloud_runner._TURN_ENV.relay_slug = "ada"
    try:
        proc, err = cloud_runner._spawn_cli(T, [sys.executable, "-c", "print('hi')"], tmp_path,
                                            dict(os.environ), tmp_path / "stderr.log")
        assert not isinstance(proc, cloud_runner.RelayProc)
        assert proc.wait(timeout=15) == 0
        if err:
            err.close()
    finally:
        cloud_runner._TURN_ENV.relay_turn = ""


def test_a_turn_user_attempt_is_signalled_through_the_broker(cloud_runner, monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(cloud_runner, "_turn_broker", lambda op, body=b"", **f: asked.append((op, f)) or {"ok": True})
    d = tmp_path / T / "attempt-2"
    d.mkdir(parents=True)
    proc = cloud_runner.RelayProc(d, {"child_pid": 999999, "host_pid": 999998}, turn_user=True)
    monkeypatch.setattr(proc, "poll", lambda: None)
    proc.terminate()
    proc.kill()
    assert asked == [("signal", {"turn": T, "attempt": 2, "sig": "TERM"}),
                     ("signal", {"turn": T, "attempt": 2, "sig": "KILL"})]


def test_the_turn_broker_is_installed_only_where_turned_on(cloud_runner):
    ran = []

    def run(argv, **_kw):
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert cloud_runner.install_turn_broker({}, run=run) is False
    assert ran == [["systemctl", "disable", "--now", "canopy-turn-broker.service"]]
