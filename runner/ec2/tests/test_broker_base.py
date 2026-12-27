"""What the root daemons share (`broker_base.py`), and the files each one is made of."""
from __future__ import annotations

import ast
import json
import pathlib
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time

import aws_broker
import broker_base
import job_broker
import pytest
import turn_broker

EC2 = pathlib.Path(__file__).resolve().parent.parent
ROOT = EC2.parent.parent
DAEMONS = [job_broker, turn_broker, aws_broker]


def _imported(name: str) -> set:
    tree = ast.parse((EC2 / name).read_text())
    got = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    return got | {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}


@pytest.mark.parametrize("daemon", DAEMONS, ids=lambda d: d.__name__)
def test_a_daemon_is_installed_with_every_file_it_imports(daemon):
    """A part missing from the bundle is a daemon that doesn't start, on every box at once."""
    ours = {p.stem for p in EC2.glob("*.py")}
    for name in daemon.BUNDLE:
        needs = _imported(name)
        assert {f"{n}.py" for n in needs & ours} <= set(daemon.BUNDLE), name
        # `cryptography`: the system python's own, imported only when a sealed session is opened.
        assert needs - ours - {"cryptography"} <= set(sys.stdlib_module_names), name


@pytest.mark.parametrize("daemon", DAEMONS, ids=lambda d: d.__name__)
def test_the_runner_installs_the_files_the_daemon_names(cloud_runner, monkeypatch, daemon):
    monkeypatch.setattr(cloud_runner, "_broker_refs", lambda run: ["abc"])
    monkeypatch.setattr(cloud_runner, "_git_root", lambda _show, what, run=None: subprocess.CompletedProcess(
        [], 0 if what.endswith(".py") else 128, "# x\n", ""))
    assert tuple(getattr(cloud_runner, f"_{daemon.__name__}_files")(None)) == daemon.BUNDLE


@pytest.mark.parametrize("daemon", DAEMONS, ids=lambda d: d.__name__)
def test_a_change_to_any_of_its_files_updates_the_boxes(daemon):
    script = re.search(r"^SHA_PATHS=\((.*)\)$", (EC2 / "update_runner.sh").read_text(), re.M).group(1)
    listed = {p.strip('"') for p in script.split()}
    assert {f"runner/ec2/{name}" for name in daemon.BUNDLE} <= listed


@pytest.mark.parametrize("text,want", [("systemd 255 (255.4-1ubuntu8)\n+PAM", 255), ("systemd 249\n", 249), ("", 0),
                                       ("nope", 0)])
def test_systemd_version_read(text, want):
    assert broker_base.systemd_version(lambda argv, **kw: subprocess.CompletedProcess(argv, 0, text, "")) == want


def test_only_real_users_are_runners(tmp_path):
    path = tmp_path / "runners.json"
    path.write_text(json.dumps({"runners": [{"uid": 1001, "id": "a"}, {"uid": 0, "id": "root"}, {"id": "none"},
                                            {"uid": True, "id": "b"}, {"uid": "1002", "id": "c"}]}))
    assert set(broker_base.runner_rows(str(path))) == {1001}
    assert broker_base.runner_rows(str(tmp_path / "gone")) == {}


class _Asked(broker_base.RunnerRequest):
    name, log = "test daemon", staticmethod(lambda msg: None)

    def caller(self, uid):
        return uid if uid == 1001 else None

    def reply(self, req, rest, caller):
        if req["op"] == "refuse":
            refusal = broker_base.Refused("Not today.")
            refusal.extra = {"wedged": True}
            raise refusal
        if req["op"] == "crash":
            raise RuntimeError("a secret detail")
        return {"ok": True, "rest": rest.decode()}


@pytest.fixture
def daemon():
    uid = {"is": 1001}
    path = str(pathlib.Path(tempfile.mkdtemp(prefix="bb-", dir="/tmp")) / "s")
    server = broker_base.listen(path, lambda p: broker_base.Server(p, _Asked, uid_of=lambda conn: uid["is"],
                                                                   max_connections=2))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def connect():
        conn = socket.socket(socket.AF_UNIX)
        conn.settimeout(10)
        conn.connect(path)
        return conn

    def ask(line: bytes):
        with connect() as conn:
            conn.sendall(line)
            answer = json.loads(conn.makefile().readline())
        # Answered before its slot is free again: the next request would be told "busy".
        until = time.monotonic() + 10
        while server._slots._value < 2 and time.monotonic() < until:
            time.sleep(0.005)
        return answer
    ask.uid, ask.connect = uid, connect
    yield ask
    server.shutdown()
    server.server_close()


def test_a_request_is_answered_or_refused_in_a_sentence(daemon):
    assert daemon(b'{"op": "x"}\nabc') == {"ok": True, "rest": "abc"}
    assert daemon(b'{"op": "refuse"}\n') == {"error": "Not today.", "wedged": True}
    assert daemon(b"nonsense\n") == {"error": "That isn't a request."}
    assert daemon(b"\xff\xfe\n") == {"error": "That isn't a request."}
    assert daemon(b'{"op": "crash"}\n') == {"error": "The test daemon hit an error."}, "and not what broke"
    daemon.uid["is"] = 1002
    assert daemon(b'{"op": "x"}\n') == {"error": "uid 1002 is not a runner on this machine"}


def test_idle_connections_cannot_take_every_thread(daemon):
    held = [daemon.connect() for _ in range(2)]
    try:
        with daemon.connect() as conn:   # read only: it is answered and closed before it could send
            conn.settimeout(10)
            assert json.loads(conn.recv(4096)) == {"error": "busy: too many connections"}
    finally:
        for conn in held:
            conn.close()
