#!/usr/bin/env python3
"""The turn broker on real systemd: the half every other test here stubs. For a throwaway machine
only, as root (`.github/workflows/turn-broker-systemd.yml`); on a box, `turn_self_check.py` is the check.

It isn't a pytest file: conftest.py swaps `systemctl` for one that refuses, and this needs the real
one. It runs the broker's own self check, then a turn the way a runner does: `cloud_runner.py`, as
the runner's user, through the broker's socket. A FAIL is exit 1."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import pwd
import shutil
import subprocess
import sys
import threading
import time

EC2 = pathlib.Path(__file__).resolve().parent.parent
OPT = pathlib.Path("/opt/canopy-runner")
RUNNER, AGENT = "t", "probe"
HOME = pathlib.Path("/home/canopy-t")
FAILED = []
CHAT = "b0ab46b4-4f83-4943-b7ba-86592e51cc96"

#: The runner's half, run as the runner: ready a chat's folder and a turn's own, run a CLI in each,
#: and let the finished one go. Prints one JSON line.
AS_THE_RUNNER = """
import importlib.util, json, os, pathlib, sys
spec = importlib.util.spec_from_file_location("cloud_runner", "/opt/canopy-runner/cloud_runner.py")
cr = importlib.util.module_from_spec(spec); sys.modules["cloud_runner"] = cr; spec.loader.exec_module(cr)
cr._api = lambda *a, **k: (200, {})
cr._fetch_clone = lambda *a, **k: True
cr._refresh_agent_plugin = lambda *a, **k: None
cr._clone_refresh_env = lambda slug, env: env
out = {"took_back": cr.take_back_agent_clones()}
script = ("id -un; git rev-parse HEAD; git log -1 --format=%s; readlink /proc/self/ns/ipc; "
          "stat -c %U /proc/[0-9]* 2>/dev/null | sort -u | tr '\\n' ' '; echo; git status --porcelain; echo x > made")
cli = ["/bin/sh", "-c", script]
def turn(n, session, cli=cli, **env):
    tid = f"00000000-0000-4000-8000-00000000000{n}"
    t = {"id": tid, "agent_slug": "probe", "chat_session_id": session}
    cr._TURN_ENV.own_user = cr._runs_as_own_user(t)
    cr._TURN_ENV.relay_turn, cr._TURN_ENV.relay_slug = tid, "probe"
    cr._chat_session_id = lambda _t: session
    cwd = cr._turn_cwd(t, tid)
    proc = cr.RelayProc.spawn(tid, cli, cwd=cwd, env={"PATH": "/usr/bin:/bin", **env}, stdin=False, executor="cli")
    said = "".join(proc.stdout)
    return cwd, {"code": proc.wait(timeout=60), "said": said.split("\\n"), "adopted": cr._adopted_link(cwd)}
_cwd, out["chat"] = turn(1, "chat-1")
_cwd, out["again"] = turn(2, "chat-1")
own, out["own"] = turn(3, "")
out["kept"] = not cr._release_agent_worktree(own) and own.is_symlink()
(own / "made").unlink()
out["released"] = cr._release_agent_worktree(own) and not own.is_symlink()
ask = ("import json, os, socket\\n"
       "for value in json.loads(os.environ['SEALED']):\\n"
       "    s = socket.socket(socket.AF_UNIX); s.connect('/run/canopy-aws/sock')\\n"
       "    s.sendall(json.dumps({'op': 'open_chat_secret', 'name': 'A_KEY', 'value_zk': value}).encode() + b'\\\\n')\\n"
       "    print(s.makefile().readline().strip())\\n")
_cwd, out["shared"] = turn(4, "chat-2", ["/usr/bin/python3", "-c", ask], SEALED=os.environ["SEALED"],
                           CANOPY_CHAT_SESSION=os.environ["CHAT"])
print(json.dumps(out))
"""


def say(ok, what) -> None:
    print(("PASS  " if ok else "FAIL  ") + str(what), flush=True)
    if not ok:
        FAILED.append(what)


def as_runner(argv, **env) -> subprocess.CompletedProcess:
    pw = pwd.getpwnam("canopy-t")
    return subprocess.run([str(a) for a in argv], user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/",
                          capture_output=True, text=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(HOME), "GIT_AUTHOR_NAME": "t",
                               "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@example.com", **env})


def set_up() -> None:
    """A runner with one agent and one plugin, on a machine whose root installed this code."""
    subprocess.run(["useradd", "-m", "-d", str(HOME), "-s", "/bin/bash", "canopy-t"], check=True)
    os.chmod(HOME, 0o700)
    pw = pwd.getpwnam("canopy-t")
    (OPT / "turn-broker").mkdir(parents=True)
    shutil.copy(EC2 / "cloud_runner.py", OPT / "cloud_runner.py")
    for file in EC2.glob("*.py"):
        shutil.copy(file, OPT / "turn-broker" / file.name)
    etc = pathlib.Path("/etc/canopy-runner")
    etc.mkdir()
    (etc / "runners.json").write_text(json.dumps(
        {"runners": [{"id": RUNNER, "uid": pw.pw_uid, "user": "canopy-t", "home": str(HOME), "kms_key": "k"}]}))
    (etc / "egress.state.json").write_text(json.dumps({"applied": {RUNNER: False}}))
    plugins = HOME / ".claude" / "plugins"
    script = f"""
set -e
mkdir -p {plugins}/cache/m/p/1/skills/s {HOME}/work {HOME}/agents
echo hello > {plugins}/cache/m/p/1/skills/s/SKILL.md
echo '{{"version": 2, "plugins": {{}}}}' > {plugins}/installed_plugins.json
echo '{{}}' > {plugins}/known_marketplaces.json
echo '{{}}' > {HOME}/.claude/settings.json
git init -q -b main {HOME}/origin
git -C {HOME}/origin commit -q --allow-empty -m start
git clone -q {HOME}/origin {HOME}/agents/{AGENT}
"""
    done = as_runner(["/bin/sh", "-c", script])
    if done.returncode != 0:
        sys.exit(f"setup: {done.stderr}")


def load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def egress_for_real(cr) -> None:
    """The egress rules on real iptables: one runner locked, loaded again, refused, then let go."""
    uid = pwd.getpwnam("canopy-t").pw_uid
    runners = [{"id": RUNNER, "uid": uid}, {"id": "other", "uid": uid + 1}]
    probe = ["/usr/bin/python3", "-c", "import socket; socket.create_connection(('1.1.1.1', 443), 5)"]

    def chain() -> list:
        return subprocess.run(["iptables", "-S", cr.EGRESS_CHAIN], capture_output=True, text=True).stdout.split("\n")

    def jumps() -> int:
        out = subprocess.run(["iptables", "-S", "OUTPUT"], capture_output=True, text=True).stdout
        return out.count(f"-j {cr.EGRESS_CHAIN}")
    say(as_runner(probe).returncode == 0, "a runner that isn't locked reaches the internet")
    say("iptables" in cr.egress_rules(runners, locked={RUNNER}), "the egress rules load")
    first = chain()
    say(as_runner(probe).returncode != 0, "a locked runner does not")
    cr.egress_rules(runners, locked={RUNNER})
    say(chain() == first and jumps() == 1, f"loading them again changes nothing ({first})")
    try:
        cr.egress_rules([{"id": RUNNER, "uid": 2**32 + uid}], locked={RUNNER})
        say(False, "rules iptables refuses are an error")
    except RuntimeError:
        say(chain() == first, "rules iptables refuses leave the ones there were")
    cr.egress_rules(runners)
    say(as_runner(probe).returncode == 0, "and let go, it reaches it again")


def aws_broker_for_real() -> list[str]:
    """The AWS broker on its own socket, over a key held here where a box has KMS. -> a value sealed to
    it for the chat CHAT, and one for another chat."""
    from cryptography.hazmat.primitives.asymmetric import ec  # noqa: PLC0415

    ab = load("aws_broker", OPT / "turn-broker" / "aws_broker.py")
    v1 = load("zk_v1_reference", EC2.parent.parent / "docs" / "vault" / "zk-v1" / "zk_v1_reference.py")
    key = ec.generate_private_key(ec.SECP256R1())

    class Kms:
        def public_key(self, _id):
            return v1.jwk(key.public_key())

        def derive(self, _id, peer):
            point = b"\x04" + v1.unb64u(peer["x"]) + v1.unb64u(peer["y"])
            return key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), point))

    server = ab.listen(ab.SOCKET_PATH, lambda path: ab.Broker(path, None, Kms()))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return [v1.seal_value("opened", f"session:{chat}", "A_KEY", 0,
                          [("device", v1.jkt(key.public_key()), key.public_key())],
                          [ec.generate_private_key(ec.SECP256R1())], [os.urandom(12)])
            for chat in (CHAT, CHAT.replace("b0", "b1", 1))]


def main() -> int:
    if os.geteuid() != 0 or os.environ.get("CANOPY_THROWAWAY_MACHINE") != "1":
        print("Run this as root on a throwaway machine, with CANOPY_THROWAWAY_MACHINE=1.", file=sys.stderr)
        return 2
    set_up()
    cr = load("cloud_runner", OPT / "cloud_runner.py")
    cr.imds_rules()      # as the box's own setup does
    egress_for_real(cr)
    sys.path.insert(0, str(OPT / "turn-broker"))
    import turn_broker as tb  # noqa: PLC0415  (root's installed copy)
    import turn_folders  # noqa: PLC0415
    import turn_self_check  # noqa: PLC0415
    import turn_upkeep  # noqa: PLC0415

    sealed = aws_broker_for_real()
    say(turn_self_check.self_check(RUNNER) == 0, "the broker's own self check")

    tb.install()
    for _ in range(100):
        if os.path.exists(tb.SOCKET_PATH):
            break
        time.sleep(0.2)
    done = as_runner(["/usr/bin/python3", "-c", AS_THE_RUNNER], CANOPY_BASE_URL="http://127.0.0.1:9", SEALED=json.dumps(sealed), CHAT=CHAT,
                     RUNNER_TURN_USERS="1", RUNNER_INSTANCE=RUNNER, CANOPY_RUNNER_INSTANCE=RUNNER,
                     WORK_DIR=str(HOME / "work"), AGENT_ROOT=str(HOME / "agents"))
    try:
        got = json.loads(done.stdout.splitlines()[-1])
    except (IndexError, ValueError):
        say(False, f"a runner's turns ran: {done.stdout[-1500:]} {done.stderr[-3000:]}")
        subprocess.run(["journalctl", "-u", "canopy-turn-broker.service", "--no-pager", "-n", "60"])
        return 1
    user = tb.turn_user(RUNNER, AGENT)
    head = as_runner(["git", "-C", HOME / "agents" / AGENT, "rev-parse", "HEAD"]).stdout.strip()
    say(got["took_back"] == [], f"a clone that is the runner's own is left alone ({got['took_back']})")
    for name in ("chat", "own"):
        ran = got[name]
        say(ran["code"] == 0 and ran["said"][:3] == [user, head, "start"], f"a turn in its {name} folder: {ran}")
        say(ran["adopted"], f"its {name} folder is on root's side")
        say(ran["said"][3] != os.readlink("/proc/self/ns/ipc"), f"a turn in its {name} folder has its own IPC")
        say(ran["said"][4].split() == [user], f"and sees no other user's processes ({ran['said'][4]})")
    say(got["again"]["said"][5:6] == ["?? made"], f"a chat's next turn finds what it left: {got['again']}")
    said = [json.loads(line) for line in got["shared"]["said"] if line.startswith("{")]
    say(said[:1] == [{"value": "opened"}], f"a turn opens a secret shared with its chat ({got['shared']})")
    say(len(said) == 2 and "did not open" in said[1].get("error", ""), "and not one shared with another chat")
    say(got["kept"], "a finished turn's folder with a change in it is kept")
    say(got["released"], "and let go once it has none")

    # The chat goes idle: the agent's own sweep judges it, and its link goes.
    runner = tb.load_runners()[pwd.getpwnam("canopy-t").pw_uid]
    folder = turn_folders.adopted_path(tb.TURNS_ROOT, RUNNER, AGENT, "session", "chat-1")
    link = HOME / "work/sessions/chat-1"

    def sweep_after_a_month() -> dict:
        old = time.time() - 30 * 86400
        for path in [folder, *folder.rglob("*")]:
            os.utime(path, (old, old), follow_symlinks=False)
        return turn_upkeep.sweep_home(tb.TURNS_ROOT, runner, AGENT)
    row = sweep_after_a_month()
    say(not row.get("error") and row["kept"] == 1 and link.is_symlink(), f"a chat with unsaved work stays ({row})")
    (folder / "made").unlink()
    row = sweep_after_a_month()
    say(not row.get("error") and not link.is_symlink() and folder.is_dir(), f"an idle one's link goes ({row})")
    print(f"{len(FAILED)} FAILED" if FAILED else "All passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
