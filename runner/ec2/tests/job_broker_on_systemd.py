#!/usr/bin/env python3
"""The job broker on real systemd: the half every other test here stubs. For a throwaway machine
only, as root (`.github/workflows/job-broker-systemd.yml`); on a box, `job_self_check.sh` is the check.

It isn't a pytest file: conftest.py swaps `systemctl` for one that refuses, and this needs the real
one. The box's own setup makes the user, the folder and the network rules, the broker's own entry
points start the units, and the runner's own code says what tests a definition. A FAIL is exit 1."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import socket
import struct
import sys
import tarfile
import tempfile
import threading
import uuid

EC2 = pathlib.Path(__file__).resolve().parent.parent
FAILED = []

PROBE = """
import json, os, socket, sys
def reaches(host, port):
    s = socket.socket(socket.AF_INET); s.settimeout(3)
    try:
        s.connect((host, port)); return True
    except OSError:
        return False
def writes(path):
    try:
        open(path, "w").close(); return True
    except OSError:
        return False
try:
    dns = bool(socket.getaddrinfo("pypi.org", 443))
except OSError:
    dns = False
tokens = os.environ["CANOPY_JOB_TOKENS"]
print(json.dumps({"root": os.geteuid() == 0, "env": sorted(set(os.environ) - {"LC_CTYPE"}),
    "token": open(tokens + "/probe.json").read(), "siblings": os.listdir(os.path.dirname(os.path.dirname(tokens))),
    "loopback": reaches("127.0.0.1", int(sys.argv[1])), "metadata": reaches("169.254.169.254", 80),
    "home": writes(os.environ["HOME"] + "/x"), "etc": writes("/etc/x"), "dns": dns}))
"""


def say(ok, what) -> None:
    print(("PASS  " if ok else "FAIL  ") + what, flush=True)
    if not ok:
        FAILED.append(what)


def load(name):
    spec = importlib.util.spec_from_file_location(name, EC2 / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def archive(files: dict) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, text in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(text), 0o644
            tar.addfile(info, io.BytesIO(text.encode()))
    return out.getvalue()


def ask(path, req, body=b""):
    """(the reply, its connection): an export's connection holds the slot."""
    conn = socket.socket(socket.AF_UNIX)
    conn.settimeout(120)
    conn.connect(path)
    conn.sendall(json.dumps(req).encode() + b"\n" + body)
    return json.loads(conn.makefile("rb").readline()), conn


def job(path, files, run, timeout=300) -> tuple:
    """(output, exit) of one whole job, from export to cleanup."""
    turn, data = str(uuid.uuid4()), archive(files)
    got, hold = ask(path, {"op": "export", "turn": turn, "size": len(data)}, data)
    say(got == {"ok": True}, f"an export unpacks ({got})")
    if "error" in got:
        return "", {}
    got, _ = ask(path, {"op": "write_token", "turn": turn, "provider": "probe", "size": 6}, b"secret")
    say(got == {"ok": True}, f"a token is written ({got})")
    conn = socket.socket(socket.AF_UNIX)
    conn.settimeout(timeout + 60)
    conn.connect(path)
    conn.sendall(json.dumps({"op": "start", "turn": turn, "slug": "probe", "run": run,
                             "timeout_seconds": timeout}).encode() + b"\n")
    frames, output, ended = conn.makefile("rb"), b"", {}
    while head := frames.read(5):
        payload = frames.read(struct.unpack(">I", head[1:])[0])
        if head[:1] == b"X":
            ended = json.loads(payload)
            break
        output += payload
    got, _ = ask(path, {"op": "cleanup"})
    say(got == {"ok": True}, f"cleanup works ({got})")
    hold.close()
    return output.decode("utf-8", "replace"), ended


def main() -> int:
    if os.geteuid() != 0 or os.environ.get("CANOPY_THROWAWAY_MACHINE") != "1":
        print("Run this as root on a throwaway machine, with CANOPY_THROWAWAY_MACHINE=1.", file=sys.stderr)
        return 2
    sys.path.insert(0, str(EC2))
    broker, runner = load("job_broker"), load("cloud_runner")
    say(runner.setup_jobs({}, locked=False), "the box's setup makes the user, its folder and the rules")

    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    socket.create_connection(("127.0.0.1", port), timeout=5).close()   # so that a refusal means something

    path = os.path.join(tempfile.mkdtemp(), "sock")
    server = broker.JobBroker(path, runner_uids=lambda: {0})
    server.boot_sweep()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    status, _ = ask(path, {"op": "status"})
    say(status.get("supported") and status.get("job_user") and not status.get("uncleared"), f"status: {status}")

    output, ended = job(path, {"probe.py": PROBE}, ["python3", "probe.py", str(port)])
    say(ended == {"rc": 0, "timed_out": False}, f"a job runs and exits 0 ({ended})")
    try:
        saw = json.loads(output)
    except ValueError:
        saw = {}
        say(False, f"the probe reported: {output!r}")
    else:
        turn = saw.pop("siblings")
        say(len(turn) == 1, f"a job sees only its own folder ({turn})")
        want = {"root": False, "env": sorted(broker.SIX), "token": "secret", "loopback": False, "metadata": False,
                "home": True, "etc": False, "dns": True}
        for key, value in want.items():
            say(saw.get(key) == value, f"a job's {key}: {saw.get(key)}, expected {value}")

    for name, body, rc in (("pass", "def test_it():\n    import yaml\n", 0),
                           ("fail", "def test_it():\n    assert False\n", 1)):
        files = {"tests/test_it.py": body}
        output, ended = job(path, files, runner._definition_check_spec(archive(files)).run)
        say(ended.get("rc") == rc, f"a definition whose tests {name} exits {rc} ({ended})")
        if ended.get("rc") != rc or f"1 {name}ed" not in output:
            say(False, f"pytest ran and said so: {output[-3000:]}")

    say(os.listdir(broker.JOBS_ROOT) == [], "nothing is left in the jobs folder")
    print(f"{len(FAILED)} FAILED" if FAILED else "All passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
