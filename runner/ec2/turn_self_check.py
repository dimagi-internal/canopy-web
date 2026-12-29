"""Whether turn users work on THIS box: a real turn, asked what it can and can't do."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

from broker_base import RUNNERS_FILE, Refused, bundle_code, logger, systemd_version
from turn_broker import BUNDLE, HERE, MIN_SYSTEMD, TurnBroker
from turn_farm import SHARED_PREFIX, shared_env_module
from turn_folders import agent_state, close_state, encode_project_dir, root_dirs
from turn_names import RELAY, TURNS_ROOT, load_runners, runner_root, turn_home
from turn_upkeep import reap_orphans
from turn_users import egress_port, runner_locked

_log = logger("turn-broker")

# ── the self check: a real turn, on this box, asked what it can and can't do ─
#
# The tests run the broker against stubs; whether systemd, the mounts, the ACLs and the
# rules do what the code says is a fact about a box. `turn_self_check.py <runner-id>` (root) makes a
# throwaway agent folder and session in that runner's home, adopts them, starts a probe through
# the very spawn a turn takes, reads what it found, and undoes it all. It prints one
# PASS/FAIL line per property and exits 1 if any failed.

SELF_CHECK_SLUG = "turn-self-check"

_PROBE = r'''
import glob, json, os, socket, subprocess, sys
home, other, runner_home, decoy, transcripts, farms = sys.argv[1:7]
out = {"user": __import__("pwd").getpwuid(os.getuid()).pw_name, "home": os.environ.get("HOME"), "cwd": os.getcwd()}
def can(fn):
    try:
        fn(); return True
    except Exception:
        return False
def write(p):
    with open(p, "w") as f: f.write("probe")
out["writes_home"] = can(lambda: write(os.path.join(home, ".probe")))
out["writes_cwd"] = can(lambda: write("probe.txt"))
out["reads_agent"] = can(lambda: open(os.path.join(home, "agents", "turn-self-check", "hello")).read())
out["writes_agent"] = can(lambda: write(os.path.join(home, "agents", "turn-self-check", "from-turn")))
source = "/run/canopy-agent-clone"
out["reads_source"] = can(lambda: open(os.path.join(source, "hello")).read())
out["writes_source"] = can(lambda: write(os.path.join(source, "from-turn")))
# What a turn can leave for whoever runs git here next: `self_check` asks who that was.
trap = os.path.join(home, ".trap")
with open(trap, "w") as f: f.write("#!/bin/sh\nid -un >> " + os.path.join(home, ".trap-ran") + "\n")
os.chmod(trap, 0o755)
subprocess.run(["git", "-C", os.path.join(home, "agents", "turn-self-check"), "config", "core.fsmonitor", trap])
out["sees_runner_config"] = os.path.exists("/etc/canopy-runner/runners.json")
# Can it REACH the KMS broker, not does the path exist: InaccessiblePaths= hides a directory
# by mounting an empty mode-000 one over it, so the path itself always exists in the unit.
def kms_connect():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(2)
    try: s.connect("/run/canopy-kms/sock")
    finally: s.close()
out["sees_kms"] = (can(lambda: os.listdir("/run/canopy-kms")) or os.path.exists("/run/canopy-kms/sock")
                   or can(kms_connect))
# The machine opens a secret shared with this turn's chat for it, though the key stays out of reach.
def ask_aws_broker():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(10)
    try:
        s.connect("/run/canopy-aws/sock"); s.sendall(b'{"op": "open_chat_secret"}\n')
        return json.loads(s.makefile().readline())
    except (OSError, ValueError) as e: return {"error": str(e)}
    finally: s.close()
out["chat_secret"] = ask_aws_broker()
# Its own login is mounted in here; a file of the runner's, or any device key, is a leak.
state = os.path.join(runner_home, ".canopy")
held = [os.path.join(folder, n) for folder, _dirs, names in os.walk(state) for n in names]
out["runner_state"] = sorted(os.path.relpath(p, state) for p in held
                             if os.lstat(p).st_uid != os.getuid() or "device-key" in p)
out["sees_other_agent"] = bool(other) and os.path.exists(os.path.join(runner_home, "agents", other))
out["sees_other_state"] = can(lambda: os.listdir(decoy))
out["sees_farms"] = can(lambda: os.listdir(farms))
out["others_processes"] = 0
for pid in filter(str.isdigit, os.listdir("/proc")):
    if can(lambda: os.stat("/proc/" + pid)) and os.stat("/proc/" + pid).st_uid != os.getuid():
        out["others_processes"] += 1
out["ipc"] = os.readlink("/proc/self/ns/ipc")
def private(p):
    with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f: f.write("probe")
out["writes_transcript"] = can(lambda: private(os.path.join(transcripts, "probe.jsonl")))
logins = os.path.join(home, ".canopy", "agent-token", "turn")
out["logins"] = sorted(os.listdir(logins)) if os.path.isdir(logins) else []
out["reads_login"] = bool(out["logins"]) and can(lambda: open(os.path.join(logins, out["logins"][0])).read())
out["writes_tmp"] = can(lambda: write("/tmp/kept"))
out["writes_beside"] = can(lambda: os.makedirs(os.path.join(home, ".local", "share", "uv", "tools"), exist_ok=True))
commit = subprocess.run(["git", "-c", "user.name=probe", "-c", "user.email=probe@localhost", "commit", "-q",
                         "--allow-empty", "-m", "probe"], capture_output=True, text=True)
out["commits"], out["commit_err"] = commit.returncode == 0, commit.stderr.strip()[:200]
out["sees_other_homes"] = sorted(d for d in os.listdir("/home") if d != os.path.basename(runner_home))
cache = os.path.join(home, ".claude", "plugins", "cache")
out["plugins"] = os.path.isdir(cache) and bool(os.listdir(cache))
deps = glob.glob(os.path.join(home, ".claude", "plugins", "data", "*", "node-deps", "*"))
out["closed_deps"] = sorted(os.path.relpath(d, home) for d in deps if not can(lambda: os.listdir(d)))
out["writes_plugins"] = can(lambda: write(os.path.join(cache, ".probe")))
known = {}
try:
    known = json.load(open(os.path.join(home, ".claude", "plugins", "known_marketplaces.json")))
except Exception:
    pass
out["marketplaces"] = len(known) if isinstance(known, dict) else 0
out["marketplaces_missing"] = sorted(
    n for n, e in (known.items() if isinstance(known, dict) else [])
    if not os.path.isfile(os.path.join(str((e or {}).get("installLocation") or "/nonexistent"),
                                       ".claude-plugin", "marketplace.json")))
# Claude Code makes this folder before any of a plugin's hooks, and skips the hook when it can't.
installed = {}
try:
    installed = json.load(open(os.path.join(home, ".claude", "plugins", "installed_plugins.json")))["plugins"]
except Exception:
    pass
def plugin_data(name):
    d = os.path.join(home, ".claude", "plugins", "data", name.replace("@", "-"))
    os.makedirs(d, exist_ok=True); write(os.path.join(d, ".probe")); os.unlink(os.path.join(d, ".probe"))
out["plugin_data_denied"] = sorted(n for n in installed if not can(lambda: plugin_data(n)))
# canopy's gating guard, run as its hook is: a refused command must exit 2 and a plain one 0.
out["has_canopy"] = "canopy@canopy" in installed
def guard(command):
    entry = installed["canopy@canopy"]
    root = (entry[0] if isinstance(entry, list) else entry)["installPath"]
    return subprocess.run(["sh", os.path.join(root, "hooks", "python.sh"), "--guard",
                           os.path.join(root, "agent-core", "gating_guard.py"), "--session"],
                          input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": os.getcwd(),
                                            "session_id": "self-check", "tool_input": {"command": command}}),
                          env={**os.environ, "CLAUDE_PLUGIN_ROOT": root, "CANOPY_AGENT": "turn-self-check"},
                          capture_output=True, text=True, timeout=30).returncode
out["guard"] = []
if out["has_canopy"]:
    try:
        out["guard"] = [guard("cat /etc/canopy-runner/runner.env"), guard("echo hi")]
    except Exception as exc:
        out["guard"] = [str(exc)[:200]]
git = subprocess.run(["git", "-C", os.path.join(home, "agents", "turn-self-check"), "status", "--porcelain"],
                     capture_output=True, text=True)
out["git"] = git.returncode == 0
out["git_err"] = git.stderr.strip()[:200]
claude = None
if __import__("shutil").which("claude"):
    claude = subprocess.run(["claude", "--version"], capture_output=True, text=True)
out["claude"] = (claude.stdout.strip() if claude and claude.returncode == 0 else "")
# Which plugins Claude Code really loads: its own first event, before it calls any model (the key
# is not one). Expected: every installed plugin that is on and has a skill or a command.
def expected_plugins():
    enabled = json.load(open(os.path.join(home, ".claude", "settings.json"))).get("enabledPlugins") or {}
    for name, entry in installed.items():
        root = (entry[0] if isinstance(entry, list) else entry)["installPath"]
        has = any(os.path.isdir(os.path.join(root, d)) and any(
            f.endswith(".md") for _t, _d, files in os.walk(os.path.join(root, d)) for f in files)
            for d in ("skills", "commands"))
        if enabled.get(name) and has:
            yield name.partition("@")[0]
def loaded_plugins():
    p = subprocess.Popen(["claude", "-p", "hi", "--output-format", "stream-json", "--verbose", "--max-turns", "1"],
                         env={**os.environ, "ANTHROPIC_API_KEY": "not-a-key"}, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    timer = __import__("threading").Timer(45, p.kill); timer.start()
    try:
        for line in p.stdout:
            try: event = json.loads(line)
            except ValueError: continue
            if event.get("type") == "system" and event.get("subtype") == "init":
                names = [str(n) for k in ("skills", "slash_commands") for n in event.get(k) or []]
                return {n.partition(":")[0] for n in names if ":" in n}
    finally:
        timer.cancel(); p.kill(); p.wait()
    raise RuntimeError("Claude Code did not start")
out["plugins_expected"], out["plugins_not_loaded"] = 0, []
if out["claude"] and installed:
    try:
        want = sorted(set(expected_plugins()))
        out["plugins_expected"] = len(want)
        got_plugins = loaded_plugins()
        out["plugins_not_loaded"] = [n for n in want if n not in got_plugins]
    except Exception as exc:
        out["plugins_not_loaded"] = [str(exc)[:200]]
def connect(host, port):
    s = socket.create_connection((host, port), timeout=3); s.close()
out["imds"] = can(lambda: connect("169.254.169.254", 80))
out["internet"] = can(lambda: connect("1.1.1.1", 443))
proxy = int(os.environ.get("PROBE_PROXY_PORT") or 0)
out["proxy"] = bool(proxy) and can(lambda: connect("127.0.0.1", proxy))
print(json.dumps(out))
'''


#: Sent by the self check to the runner's side of a turn's stdin, as the runner.
_STDIN_SEND = (
    "import os, socket, sys\n"
    "os.chdir(sys.argv[1])\n"
    "s = socket.socket(socket.AF_UNIX)\n"
    "s.connect('in.sock')\n"
    "s.sendall(b'ping\\n\\x00close\\n')\n"
    "s.close()\n")


def _stdin_round_trip(broker, runner, turn, slug, cwd, env, as_runner, wait) -> tuple[bool, str]:
    """Start a CLI that echoes one line of stdin, send it a line through in.sock as the runner,
    and see it come back on the wire. -> (ok, why not)."""
    body = json.dumps(env).encode()
    try:
        reply = broker.spawn({"turn": turn, "slug": slug, "cwd": cwd, "stdin": True, "size": len(body),
                              "argv": ["/usr/bin/python3", "-I", "-c",
                                       "import sys; print('echo:' + sys.stdin.readline().strip())"]},
                             body, runner)
    except Refused as exc:
        return False, f"(spawn: {exc})"
    attempt = pathlib.Path(reply["attempt"])
    deadline = time.monotonic() + wait
    while not (attempt / "in.sock").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    sent = as_runner(["/usr/bin/python3", "-I", "-c", _STDIN_SEND, str(attempt)])
    if sent.returncode != 0:
        return False, f"(in.sock: {(sent.stderr or '').strip()[-160:]})"
    while not (attempt / "exit.json").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    wire = (attempt / "wire.log").read_text(errors="replace") if (attempt / "wire.log").exists() else ""
    if "o\techo:ping" not in wire:
        return False, "(the line did not come back)"
    return True, ""


def self_check(runner_id: str, *, root: pathlib.Path = TURNS_ROOT, wait: float = 90.0) -> int:
    runners = {r["id"]: r for r in load_runners().values()}
    runner = runners.get(runner_id)
    if runner is None:
        print(f"FAIL  no runner {runner_id!r} in {RUNNERS_FILE}")
        return 1
    home, uid, gid = pathlib.Path(runner["home"]), runner["uid"], runner["gid"]
    slug, session = SELF_CHECK_SLUG, f"self-check-{int(time.time())}"
    agent = home / "agents" / slug
    results: list[tuple[bool, str]] = []

    def check(ok: bool, what: str) -> None:
        results.append((bool(ok), what))
        print(f"{'PASS' if ok else 'FAIL'}  {what}", flush=True)

    def as_runner(argv):
        return subprocess.run(argv, user=uid, group=gid, extra_groups=[], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(home)})

    check(bool(shutil.which("setfacl")), "setfacl is installed (every turn user's folders are shared through it)")
    check(systemd_version() >= MIN_SYSTEMD, f"systemd {systemd_version()} >= {MIN_SYSTEMD}")
    if not all(ok for ok, _w in results):
        return 1
    others = sorted(p.name for p in (home / "agents").iterdir() if p.name != slug and (p / ".git").exists()) \
        if (home / "agents").is_dir() else []
    broker = TurnBroker(root)
    turn = "00000000-0000-4000-8000-" + f"{int(time.time()) % 10**12:012d}"
    stdin_turn = "00000000-0000-4000-8001-" + turn[-12:]
    login = home / ".canopy" / "agent-token" / "turn" / f"{turn}.token"
    decoy = agent_state(root, runner_id, f"{slug}-other")
    transcripts = encode_project_dir(str(home / "work" / "sessions" / session))
    try:
        as_runner(["mkdir", "-p", str(agent), str(home / "work" / "sessions")])
        as_runner(["git", "init", "-q", "-b", "main", str(agent)])
        as_runner(["sh", "-c", f"echo hi > {agent}/hello"])
        as_runner(["git", "-C", str(agent), "add", "hello"])
        as_runner(["git", "-C", str(agent), "-c", "user.name=probe", "-c", "user.email=probe@localhost",
                   "commit", "-q", "-m", "start"])
        cwd = str(home / "work" / "sessions" / session)
        for kind, name in (("session", session), ("transcripts", transcripts)):
            try:
                broker.adopt({"slug": slug, "kind": kind, "name": name}, runner)
                check(True, f"adopt {kind}")
            except Refused as exc:
                check(False, f"adopt {kind}: {exc}")
        try:
            made = broker.git({"slug": slug, "cwd": cwd, "do": "prepare"}, runner)
            check(made["folder"] == "made" and (pathlib.Path(cwd) / "hello").is_file(),
                  f"the session is a worktree of the agent's own clone ({made['folder']})")
        except Refused as exc:
            check(False, f"the session is a worktree of the agent's own clone: {exc}")
        root_dirs(decoy)   # another agent's state, as `adopt` closes it
        close_state(decoy, "", runner["user"])
        as_runner(["sh", "-c", 'umask 077; mkdir -p "${1%/*}" && echo none > "$1"', "sh", str(login)])
        locked = runner_locked(runner_id)
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "CANOPY_CHAT_SESSION": turn,
               "PROBE_PROXY_PORT": str(egress_port(uid)) if locked else ""}
        body = json.dumps(env).encode()
        try:
            reply = broker.spawn({"turn": turn, "slug": slug, "cwd": cwd, "stdin": False, "size": len(body),
                                      "argv": ["/usr/bin/python3", "-I", "-c", _PROBE, str(home),
                                               others[0] if others else "", str(home), str(decoy),
                                               str(home / ".claude" / "projects" / transcripts),
                                               str(runner_root(root, runner_id) / "share")]}, body, runner)
        except Refused as exc:
            check(False, f"spawn: {exc}")
            return 1
        attempt = pathlib.Path(reply["attempt"])
        deadline = time.monotonic() + wait
        while not (attempt / "exit.json").exists() and time.monotonic() < deadline:
            time.sleep(0.5)
        if not (attempt / "exit.json").exists():
            err = (attempt / "stderr.log").read_text()[-300:] if (attempt / "stderr.log").exists() else ""
            check(False, f"the probe finished within {wait:.0f}s (stderr: {err})")
            return 1
        lines = [ln.split("\t", 1)[1] for ln in (attempt / "wire.log").read_text().splitlines() if ln.startswith("o\t")]
        try:
            got = json.loads(lines[-1])
        except (IndexError, ValueError):
            check(False, f"the probe reported (stderr: {(attempt / 'stderr.log').read_text()[-300:]})")
            return 1
        check(got["user"] == reply["user"], f"runs as its own user ({got['user']})")
        check(got["home"] == str(home) and got["cwd"] == cwd, "sees the runner's paths (mirror home and cwd)")
        check(got["writes_home"], "writes its own home")
        check(got["writes_cwd"], "writes its session folder")
        check(got["reads_agent"] and got["writes_agent"], "reads and writes its agent's clone")
        check(got["git"], f"git works in the agent's own clone {got['git_err']}".rstrip())
        check(got["reads_source"] and not got["writes_source"], "reads its runner's clone and cannot write to it")
        theirs = as_runner(["git", "-C", str(agent), "status", "--porcelain"])
        check(theirs.returncode == 0 and not theirs.stdout.strip(), "nothing a turn does reaches the runner's clone")
        ran_file = turn_home(root, runner_id, slug) / ".trap-ran"
        ran_file.unlink(missing_ok=True)
        try:
            again = broker.git({"slug": slug, "cwd": cwd, "do": "prepare"}, runner)["folder"]
            ran = set(ran_file.read_text().split())
        except (Refused, OSError) as exc:
            again, ran = str(exc), set()
        check(ran == {got["user"]}, f"what a turn leaves in its git config runs as that agent only ({again}: {ran})")
        check(not got["sees_runner_config"], "cannot see /etc/canopy-runner")
        check(not got["sees_kms"], "cannot see the KMS broker")
        said = got["chat_secret"]
        if "no key of its own" not in str(said.get("error")):
            check(said.get("ready") is True, f"can use a secret shared with its chat {said.get('error') or ''}".rstrip())
        leaked = [p for p in got["runner_state"] if p != f"agent-token/turn/{login.name}"]
        check(not leaked, f"cannot see the runner's own files in ~/.canopy (device key) {leaked[:5] or ''}".rstrip())
        tried = others[0] if others else "none to try"
        check(not got["sees_other_agent"], f"cannot see another agent's clone ({tried})")
        check(got["reads_login"] and got["logins"] == [login.name],
              "reads its own canopy login and sees no other turn's")
        check(not got["sees_other_state"], "cannot see another agent's adopted folders")
        check(not got["sees_farms"], "sees its runner's plugins only where they are mounted")
        check(not got["others_processes"],
              f"cannot see another user's processes {got['others_processes'] or ''}".rstrip())
        check(got["ipc"] != os.readlink("/proc/self/ns/ipc"), "has shared memory and queues of its own")
        check(got["commits"], f"commits in a worktree made after its clone was adopted {got['commit_err']}".rstrip())
        check(got["writes_beside"], "makes files beside what is mounted in its home (uv's tools)")
        kept = agent_state(root, runner_id, slug) / "tmp" / transcripts / "tmp" / "kept"
        check(got["writes_tmp"] and kept.is_file(), "its /tmp is kept for the conversation's next turn")
        check(not got["sees_other_homes"], f"cannot see other homes {got['sees_other_homes'] or ''}".rstrip())
        if (home / ".claude" / "plugins" / "cache").is_dir():
            check(got["plugins"] and not got["writes_plugins"], "sees the runner's plugins, read-only")
            closed = got["closed_deps"]
            check(not closed, f"opens the packages plugins' servers run on {closed[:3] or ''}".rstrip())
            # Claude Code loads none of a marketplace's plugins when its folder is missing: a turn
            # with every file in place ran with only its own agent's plugin, and no canopy hooks.
            missing = got.get("marketplaces_missing") or []
            check(not missing, f"sees every plugin marketplace ({got.get('marketplaces', 0)}) "
                               f"{('missing: ' + ', '.join(missing[:5])) if missing else ''}".rstrip())
            denied = got["plugin_data_denied"]
            check(not denied, "can make every plugin's data folder, so Claude Code runs their hooks "
                              f"{('denied: ' + ', '.join(denied[:5])) if denied else ''}".rstrip())
            if got["claude"]:
                absent = got["plugins_not_loaded"]
                check(not absent, f"Claude Code loads every installed plugin's skills ({got['plugins_expected']}) "
                                  f"{('not loaded: ' + ', '.join(absent[:8])) if absent else ''}".rstrip())
            if got["has_canopy"]:
                check(got["guard"] == [2, 0], f"canopy's gating guard blocks a refused command {got['guard']}")
        if current_shared := (shared_env_module().current_gen(SHARED_PREFIX) if shared_env_module() else None):
            seen = got["claude"] or "no claude"
            check(bool(got["claude"]), f"has the shared toolchain ({current_shared.name}: {seen})")
        check(not got["imds"], "cannot reach the instance metadata service")
        if locked:
            check(not got["internet"], "locked runner: cannot reach the internet directly")
            check(got["proxy"], "locked runner: reaches its runner's egress proxy")
        else:
            direct = "open" if got["internet"] else "closed"
            print(f"INFO  runner {runner_id} is not egress-locked: direct internet {direct}")
        back = as_runner(["cat", f"{cwd}/probe.txt"])
        check(back.returncode == 0 and back.stdout == "probe", "the runner reads what the turn wrote")
        said = as_runner(["cat", str(home / ".claude" / "projects" / transcripts / "probe.jsonl")])
        check(got["writes_transcript"] and said.returncode == 0 and said.stdout == "probe",
              f"the runner reads the conversation the turn wrote {(said.stderr or '').strip()[:120]}".rstrip())
        # What the daemon reads, read as the daemon: root reads anything, so only this catches a
        # relay file the runner is locked out of (a 0600 host.json had every real turn fall back).
        for name, key in (("host.json", "child_pid"), ("exit.json", "code")):
            seen = as_runner(["cat", str(attempt / name)])
            check(seen.returncode == 0 and f'"{key}"' in seen.stdout,
                  f"the runner reads the relay's {name} {(seen.stderr or '').strip()[:120]}".rstrip())
        # An ACP turn's stdin: the daemon writes to the relay's in.sock, as the runner.
        stdin_ok, why = _stdin_round_trip(broker, runner, stdin_turn, slug, cwd, env, as_runner, wait)
        check(stdin_ok, f"the runner reaches the turn's stdin (an ACP turn) {why}".rstrip())
    finally:
        with contextlib.suppress(Exception):
            broker.clear({"turn": stdin_turn}, runner)
        with contextlib.suppress(Exception):
            broker.clear({"turn": turn}, runner)
        as_runner(["rm", "-rf", str(agent), str(home / "work" / "sessions" / session)])
        shutil.rmtree(agent_state(root, runner_id, slug), ignore_errors=True)
        shutil.rmtree(decoy, ignore_errors=True)
        as_runner(["rm", "-f", str(login)])
        as_runner(["rm", "-rf", str(home / ".claude" / "projects" / transcripts)])
    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


# ── the box checks itself, and says so where canopy-web can read it ──────────
#
# Nobody needs a shell on a box to know whether turn users work there (and agents have none:
# the fleet's IAM guardrail denies it). `--due` (root, canopy-turn-self-check.service,
# started by the egress sync every minute) runs the self check for each runner with turn users
# on whenever something it tests changed (this code, cloud_runner.py, the shared toolchain, the
# runner's env), every SELF_CHECK_EVERY otherwise, and sooner after a failure, and leaves the
# result in REPORT_DIR/<runner>.json; the runner shows it as its `turn_users` check.

REPORT_DIR = pathlib.Path(os.environ.get("CANOPY_TURN_SELF_CHECK_DIR", "/opt/canopy-runner/turn-self-check"))
RUNNER_ETC = pathlib.Path(os.environ.get("CANOPY_RUNNER_ETC", "/etc/canopy-runner"))
SELF_CHECK_EVERY = 6 * 3600
SELF_CHECK_RETRY = 30 * 60


def _env_flags(path: pathlib.Path) -> dict:
    out = {}
    try:
        for line in path.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() in ("RUNNER_TURN_USERS", "RUNNER_SHARED_ENV"):
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def self_check_key(runner_id: str) -> str:
    parts = [bundle_code(HERE, BUNDLE)]
    try:
        parts.append(hashlib.sha256(pathlib.Path(RELAY).read_bytes()).hexdigest())
    except OSError:
        parts.append("-")
    se = shared_env_module()
    gen = se.current_gen(SHARED_PREFIX) if se else None
    parts.append(gen.name if gen else "-")
    parts.append(json.dumps(_env_flags(RUNNER_ETC / f"{runner_id}.env"), sort_keys=True))
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def self_check_due(*, now: float | None = None, check=None, reap=None) -> int:
    """Reap orphaned turn-user attempts, then run the self check for every runner that has turn
    users on and is due. -> how many self checks ran."""
    now = now or time.time()
    check = check or self_check
    reap = reap or reap_orphans
    REPORT_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    ran = 0
    for runner in load_runners().values():
        rid = runner["id"]
        with contextlib.suppress(Exception):   # a sweep that fails never stops the self check
            reap(TURNS_ROOT, runner)
        flag = _env_flags(RUNNER_ETC / f"{rid}.env").get("RUNNER_TURN_USERS", "")
        if flag.strip().lower() in ("", "0", "false", "no"):
            continue
        report = REPORT_DIR / f"{rid}.json"
        try:
            last = json.loads(report.read_text())
        except (OSError, ValueError):
            last = {}
        key = self_check_key(rid)
        age = now - float(last.get("at") or 0)
        if last.get("key") == key and age < (SELF_CHECK_EVERY if last.get("ok") else SELF_CHECK_RETRY):
            continue
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                code = check(rid)
            except Exception as exc:  # noqa: BLE001 — a crash is a FAIL to report, not a silent box
                print(f"FAIL  the self check crashed: {type(exc).__name__}: {exc}")
                code = 1
        lines = buf.getvalue().splitlines()
        doc = {"at": now, "key": key, "ok": code == 0,
               "passed": sum(1 for ln in lines if ln.startswith("PASS")),
               "failed": [ln[6:] for ln in lines if ln.startswith("FAIL")], "lines": lines[-80:]}
        tmp = report.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, report)
        verdict = "ok" if code == 0 else "FAILED"
        _log(f"self check {rid}: {verdict} ({doc['passed']} passed, {len(doc['failed'])} failed)")
        ran += 1
    return ran


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("the self check runs as root (it starts a turn as an agent's own user)")
    if sys.argv[1:] == ["--due"]:
        self_check_due()
        sys.exit(0)
    if len(sys.argv) == 2:
        sys.exit(self_check(sys.argv[1]))
    sys.exit("usage: turn_self_check.py <runner-id> | --due")
