#!/usr/bin/env python3
"""canopy-shared-env: ONE root-owned, read-only toolchain for every runner and turn user on a box.

Each runner user (`cu-<tree>`) installs its own uv, gog, Claude Code, ACP adapter, canopy CLI and
Playwright browsers into its home: ~10 GB a user, the same bytes in every home. An agent turn run as
its own user (`turn_broker.py`, `ct-<runner>-<agent>`) cannot see a runner's home at all, so it has
none of them. This builds them once, as root, at PREFIX:

    PREFIX/gens/<id>/            one generation, never changed once published
        bin/                     uv uvx gog claude claude-agent-acp tsx canopy canopy-repo-worktree
        tools/                   bin/ minus the last two: what a runner user puts first on PATH
        node/                    the npm packages behind those bins
        uv-tools/ python/        the canopy CLI's venv and the Python it runs on
        manifest.json            what this generation holds, and from which versions
    PREFIX/current -> gens/<id>  swapped atomically, only after a generation is built and audited
    PREFIX/ms-playwright/        browsers, by Playwright's own version dirs (shared by generations)
    PREFIX/status.json           the last run: ok, when, what failed (read by health checks)
    PREFIX/.build/               root-only (0700): download caches, the builder's HOME, the lock

The rules it exists to keep:

* **Public sources only, as root.** uv and gog from their GitHub releases, checked against the
  release's own checksums; npm packages from the registry; the canopy CLI from its public repo, at
  a commit sha. Nothing a runner user wrote is ever executed or published here: the one thing read
  from a runner's home is which Playwright versions its plugins pin, as a validated version string.
* **Read-only to everyone else.** Every file is root-owned and not group/other-writable; `audit`
  walks the generation and a generation that fails it is never made current. A cache a runner could
  write and another runner execute is how one tree plants code in another, so nothing shared is
  writable — the caches under .build/ are root's alone.
* **Never in place.** A generation is built in its final directory (uv and npm write absolute paths)
  marked `.incomplete`, made current only when whole, and the previous one is kept, so a turn that
  started on it keeps working. Older ones are removed once no process runs from them.
* **Nothing changes until something new is published.** Same versions as `current`: no build.
* **A Claude Code release waits, then proves itself.** It is taken CLAUDE_WAIT_HOURS after it came
  out (`choose_claude`), and only when it opens a session through the ACP adapter (`check_starts`,
  no sign-in needed); one that does not is never published, and `current` stays as it was.

Stdlib only; runs with the system python3. `--build` (the timer), `--check` (exit 1 if `current`
is missing or fails the audit), `--install` (write and start the units), `--claude-version [have]`
(the Claude Code a machine without this toolchain should install: bootstrap_agents.sh).
"""
from __future__ import annotations

import calendar
import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

PREFIX = pathlib.Path(os.environ.get("CANOPY_SHARED_PREFIX", "/opt/canopy-shared"))
#: Generations kept: `current` and the one before it.
KEEP_GENERATIONS = 2
#: Playwright browser builds nobody's plugins have pinned for this long are removed.
BROWSER_UNUSED_DAYS = 14
#: The canopy CLI's repo (public) and the npm packages every turn needs.
CANOPY_CLI_REPO = os.environ.get("CANOPY_CLI_REPO", "https://github.com/dimagi-internal/canopy")
CLAUDE_PACKAGE = "@anthropic-ai/claude-code"
ACP_PACKAGE = "@agentclientprotocol/claude-agent-acp"
TSX_PACKAGE = "tsx"
#: How long a Claude Code release is out before a machine takes it: a bad one is usually pulled or
#: replaced sooner. To take one at once, raise `claude_code.min_version` to it (versions.json).
CLAUDE_WAIT_HOURS = 48
#: The Python the canopy CLI runs on (uv-managed, inside the generation).
CLI_PYTHON = os.environ.get("CANOPY_SHARED_CLI_PYTHON", "3.13")
#: Where root reads which Playwright versions runners' plugins pin (version strings only).
RUNNER_HOMES_GLOB = os.environ.get("CANOPY_SHARED_RUNNER_HOMES", "/home/cu-*")

UNIT_DIR = pathlib.Path("/etc/systemd/system")
CONF_NAME = "shared_env.json"

_VERSION = re.compile(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]{1,40})?")
_STABLE = re.compile(r"\d+\.\d+\.\d+")
_SHA = re.compile(r"[0-9a-f]{40}")
_GEN_ID = re.compile(r"[0-9]{8}T[0-9]{6}-[0-9a-f]{12}")


def _log(msg: str) -> None:
    print(f"[shared-env] {msg}", flush=True)


class BuildError(Exception):
    """A step that failed, with the sentence the status file and the log carry."""


# ── what to build ────────────────────────────────────────────────────────────

def arch() -> dict:
    m = platform.machine().lower()
    if m in ("x86_64", "amd64"):
        return {"uv": "x86_64-unknown-linux-gnu", "gog": "linux_amd64"}
    if m in ("aarch64", "arm64"):
        return {"uv": "aarch64-unknown-linux-gnu", "gog": "linux_arm64"}
    raise BuildError(f"no shared toolchain for {m}")


def _http(url: str, *, timeout: int = 60) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "canopy-shared-env",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:  # noqa: S310 — fixed https hosts
        return res.read()


def latest_release(repo: str, *, http=_http) -> str:
    tag = json.loads(http(f"https://api.github.com/repos/{repo}/releases/latest")).get("tag_name") or ""
    if not re.fullmatch(r"v?" + _VERSION.pattern, tag):
        raise BuildError(f"{repo}: no usable latest release ({tag!r})")
    return tag


def npm_version(package: str, *, run=subprocess.run, env=None) -> str:
    res = run(["npm", "view", package, "version"], capture_output=True, text=True, timeout=120, env=env)
    v = (res.stdout or "").strip()
    if res.returncode != 0 or not _VERSION.fullmatch(v):
        raise BuildError(f"npm view {package}: no version ({(res.stderr or '').strip()[:200]})")
    return v


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in version.split("."))


def choose_claude(conf: dict, have: str = "", *, now: float | None = None, run=subprocess.run, env=None) -> str:
    """The Claude Code this machine should be on. A hold (`claude_code_hold`) is exactly that one.
    Otherwise the newest release that has been out CLAUDE_WAIT_HOURS, never one past npm's
    `latest` (a tag moved back is a release withdrawn), never below `claude_code_min`, and `have`
    when that is newer than the choice and still on offer: waiting is no reason to go back."""
    hold = str(conf.get("claude_code_hold") or "")
    if _VERSION.fullmatch(hold):
        return hold
    res = run(["npm", "view", CLAUDE_PACKAGE, "versions", "time", "dist-tags", "--json"],
              capture_output=True, text=True, timeout=120, env=env)
    try:
        doc = json.loads(res.stdout or "")
        latest = doc["dist-tags"]["latest"]
        # `time` also names versions that were taken down; `versions` does not.
        offered = {v for v in doc["versions"] if _STABLE.fullmatch(v) and _parts(v) <= _parts(latest)}
        out_at = {v: calendar.timegm(time.strptime(doc["time"][v][:19], "%Y-%m-%dT%H:%M:%S"))
                  for v in offered if v in doc["time"]}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise BuildError(f"npm view {CLAUDE_PACKAGE}: no versions "
                         f"({(res.stderr or '').strip()[:200]})") from None
    cutoff = (now or time.time()) - CLAUDE_WAIT_HOURS * 3600
    ready = {v for v, at in out_at.items() if at <= cutoff}
    floor = str(conf.get("claude_code_min") or "")
    ready |= {v for v in (floor, have) if v in offered}
    if not ready:
        raise BuildError(f"no {CLAUDE_PACKAGE} release has been out {CLAUDE_WAIT_HOURS} hours")
    return max(ready, key=_parts)


def git_head(repo: str, *, run=subprocess.run, env=None) -> str:
    res = run(["git", "ls-remote", repo, "HEAD"], capture_output=True, text=True, timeout=120, env=env)
    sha = (res.stdout or "").split("\t", 1)[0].strip()
    if res.returncode != 0 or not _SHA.fullmatch(sha):
        raise BuildError(f"git ls-remote {repo}: no HEAD")
    return sha


def load_conf(here: pathlib.Path) -> dict:
    """What the runner's install step pinned beside this file (the ACP adapter's version)."""
    try:
        conf = json.loads((here / CONF_NAME).read_text())
    except (OSError, ValueError):
        return {}
    return conf if isinstance(conf, dict) else {}


def packaged_claude_conf(here: pathlib.Path) -> dict:
    """`choose_claude`'s conf, from the versions.json shipped with this file's checkout."""
    try:
        claude = json.loads((here.parent / "packaging" / "versions.json").read_text()).get("claude_code") or {}
    except (OSError, ValueError, AttributeError):
        return {}
    return {"claude_code_hold": claude.get("hold"), "claude_code_min": claude.get("min_version")}


def resolve_versions(conf: dict, *, run=subprocess.run, http=_http, env=None, have: str = "",
                     now: float | None = None) -> dict:
    """Every input of a generation. Same dict as `current`'s manifest = nothing to build."""
    adapter = str(conf.get("adapter_version") or "")
    if not _VERSION.fullmatch(adapter):
        raise BuildError("no pinned ACP adapter version (shared_env.json)")
    return {
        "uv": latest_release("astral-sh/uv", http=http),
        "gog": latest_release("steipete/gogcli", http=http),
        "claude_code": choose_claude(conf, have, now=now, run=run, env=env),
        "acp_adapter": adapter,
        "tsx": npm_version(TSX_PACKAGE, run=run, env=env),
        "canopy_cli": git_head(CANOPY_CLI_REPO, run=run, env=env),
        "cli_python": CLI_PYTHON,
        # Our own script, by its text: a machine whose tools are otherwise current builds to get it.
        "repo_worktree": hashlib.sha256(repo_worktree_script().encode()).hexdigest()[:12],
    }


def pinned_playwright_versions(homes_glob: str = RUNNER_HOMES_GLOB) -> set[str]:
    """The playwright-core versions runners' plugins pin. Root only READS here, a package.json at a
    fixed depth, and keeps nothing but a string that matches a version: a planted file (or a symlink
    to one) yields no version, never its contents."""
    found: set[str] = set()
    patterns = (".claude/plugins/cache/*/*/*/node_modules/playwright-core/package.json",
                ".claude/plugins/data/*/node-deps/*/node_modules/playwright-core/package.json",
                ".npm/_npx/*/node_modules/playwright-core/package.json")
    for home in sorted(pathlib.Path("/").glob(homes_glob.lstrip("/"))):
        for pattern in patterns:
            for pkg in home.glob(pattern):
                try:
                    with open(pkg, "rb") as fh:
                        v = json.loads(fh.read(65536)).get("version")
                except (OSError, ValueError, AttributeError):
                    continue
                if isinstance(v, str) and re.fullmatch(r"\d+\.\d+\.\d+", v):
                    found.add(v)
    return found


#: Where a runner's repo checkouts say which Playwright they run their browser tests with: the lock
#: file or pinned requirements of each `WORK_DIR/repos/*/*` (`cloud_runner.repo_worktree`).
REPO_PINS = (
    ("work/repos/*/*/package-lock.json", rb'"node_modules/playwright-core":\s*\{\s*"version":\s*"(\d+\.\d+\.\d+)"'),
    ("work/repos/*/*/frontend/package-lock.json",
     rb'"node_modules/playwright-core":\s*\{\s*"version":\s*"(\d+\.\d+\.\d+)"'),
    ("work/repos/*/*/requirements*.txt", rb"(?m)^playwright==(\d+\.\d+\.\d+)\b"),
    ("work/repos/*/*/requirements/*.txt", rb"(?m)^playwright==(\d+\.\d+\.\d+)\b"),
)
#: A version's browsers are about 600 MB, and an old branch may pin an old one: the newest few only.
REPO_PINS_KEPT = 3


def repo_playwright_versions(homes_glob: str = RUNNER_HOMES_GLOB) -> set[str]:
    """The newest Playwright versions the repos checked out on this box pin. Without them a repo whose
    version no plugin shares found no browser, and each session downloaded its own. Read as
    `pinned_playwright_versions` reads: a version string or nothing."""
    found: set[str] = set()
    for home in sorted(pathlib.Path("/").glob(homes_glob.lstrip("/"))):
        for pattern, pin in REPO_PINS:
            for path in home.glob(pattern):
                try:
                    if not path.is_file():
                        continue
                    with open(path, "rb") as fh:
                        m = re.search(pin, fh.read(8 << 20))
                except OSError:
                    continue
                if m:
                    found.add(m.group(1).decode())
    newest = sorted(found, key=lambda v: tuple(map(int, v.split("."))), reverse=True)
    return set(newest[:REPO_PINS_KEPT])


# ── building a generation ───────────────────────────────────────────────────

#: Package install scripts (npm, uv's build backends, Playwright's installer) run as this user,
#: never as root. It owns only what it is building; root re-owns and locks down the result.
BUILD_USER = "canopy-shared-build"


def _kill_build_user(run, as_user) -> None:
    if as_user:
        run(["pkill", "-KILL", "-u", str(as_user[0])], capture_output=True)


def ensure_build_user(run=subprocess.run) -> tuple[int, int]:
    import pwd  # noqa: PLC0415
    try:
        pw = pwd.getpwnam(BUILD_USER)
    except KeyError:
        res = run(["useradd", "--system", "--user-group", "--no-create-home", "--home-dir", "/nonexistent",
                   "--shell", "/usr/sbin/nologin", "--comment", "canopy shared toolchain builds", BUILD_USER],
                  capture_output=True, text=True)
        if res.returncode not in (0, 9):
            raise BuildError(f"useradd {BUILD_USER} failed: {(res.stderr or '').strip()[:200]}")
        pw = pwd.getpwnam(BUILD_USER)
    return pw.pw_uid, pw.pw_gid


def as_build_user(run, as_user):
    """`run`, but every command it starts runs as the build user, with no supplementary groups."""
    if not as_user:
        return run

    def _run_as(argv, **kw):
        return run(argv, user=as_user[0], group=as_user[1], extra_groups=[], **kw)
    return _run_as


def _own(path: pathlib.Path, as_user) -> None:
    if as_user:
        os.lchown(path, *as_user)


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _extract(tarball: pathlib.Path, dest: pathlib.Path) -> None:
    with tarfile.open(tarball) as tf:
        tf.extractall(dest, filter="data")


def _find_exe(root: pathlib.Path, name: str) -> pathlib.Path:
    for p in sorted(root.rglob(name)):
        if p.is_file() and not p.is_symlink() and os.access(p, os.X_OK):
            return p
    raise BuildError(f"no executable {name!r} in the download")


def install_uv(gen: pathlib.Path, tag: str, work: pathlib.Path, *, http=_http) -> None:
    triple = arch()["uv"]
    name = f"uv-{triple}.tar.gz"
    base = f"https://github.com/astral-sh/uv/releases/download/{tag}/{name}"
    tarball = work / name
    tarball.write_bytes(http(base, timeout=300))
    want = http(base + ".sha256").decode().split()[0].strip().lower()
    if _sha256(tarball) != want:
        raise BuildError(f"uv {tag}: checksum mismatch")
    out = work / "uv"
    _extract(tarball, out)
    for exe in ("uv", "uvx"):
        shutil.copy2(_find_exe(out, exe), gen / "bin" / exe)


def install_gog(gen: pathlib.Path, tag: str, work: pathlib.Path, *, http=_http) -> None:
    version = tag.lstrip("v")
    name = f"gogcli_{version}_{arch()['gog']}.tar.gz"
    base = f"https://github.com/steipete/gogcli/releases/download/{tag}"
    tarball = work / name
    tarball.write_bytes(http(f"{base}/{name}", timeout=300))
    sums = {}
    for line in http(f"{base}/checksums.txt").decode().splitlines():
        parts = line.split()
        if len(parts) == 2:
            sums[parts[1].lstrip("*")] = parts[0].lower()
    if sums.get(name) != _sha256(tarball):
        raise BuildError(f"gog {tag}: checksum mismatch or not listed")
    out = work / "gog"
    _extract(tarball, out)
    shutil.copy2(_find_exe(out, "gog"), gen / "bin" / "gog")


#: The box's runner program: root's, readable by all, and what already runs as a turn user (`turn_names.RELAY`).
RUNNER_PROGRAM = "/opt/canopy-runner/cloud_runner.py"


def repo_worktree_script() -> str:
    return ("#!/bin/sh\n"
            "# Built by shared_env.py: this session's own checkout of a repo, made as whoever runs it.\n"
            f'exec /usr/bin/python3 "{RUNNER_PROGRAM}" repo-worktree --own-user "$@"\n')


def install_repo_worktree(gen: pathlib.Path) -> None:
    """`canopy-repo-worktree` for a turn user, which cannot see the runner's own copy in its home
    (`cloud_runner._install_repo_worktree_shim`). It holds no privilege and no login: the folder, the
    git and its credentials are the caller's. Before the build user is given bin/, where root must
    not write through a link that user may have left."""
    shim = gen / "bin" / "canopy-repo-worktree"
    shim.write_text(repo_worktree_script())
    shim.chmod(0o755)


def _run(argv: list, *, env: dict, cwd=None, timeout: int = 1800, run=subprocess.run, as_user=None) -> None:
    """A build step, through `run` — which, as root, is `as_build_user(run)`: no package manager,
    install script or git config is ever run as root. (`as_user` only says who owns new folders.)"""
    res = run(argv, env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        tail = ((res.stderr or "") + (res.stdout or "")).strip()[-400:]
        raise BuildError(f"{' '.join(map(str, argv[:4]))} failed ({res.returncode}): {tail}")


def install_node_packages(gen: pathlib.Path, versions: dict, env: dict, *, run=subprocess.run,
                          as_user=None) -> None:
    node = gen / "node"
    node.mkdir()
    _own(node, as_user)
    _run(["npm", "install", "--prefix", str(node), "--no-audit", "--no-fund", "--omit=dev",
          "--no-update-notifier",
          f"{CLAUDE_PACKAGE}@{versions['claude_code']}", f"{ACP_PACKAGE}@{versions['acp_adapter']}",
          f"{TSX_PACKAGE}@{versions['tsx']}"], env=env, run=run, as_user=as_user)
    for exe in ("claude", "claude-agent-acp", "tsx"):
        target = node / "node_modules" / ".bin" / exe
        if not os.path.lexists(target):
            raise BuildError(f"npm installed no {exe}")
        (gen / "bin" / exe).symlink_to(os.path.relpath(target, gen / "bin"))


def install_canopy_cli(gen: pathlib.Path, sha: str, env: dict, *, run=subprocess.run, as_user=None) -> None:
    uv = str(gen / "bin" / "uv")
    cli_env = {**env, "UV_TOOL_DIR": str(gen / "uv-tools"), "UV_TOOL_BIN_DIR": str(gen / "bin"),
               "UV_PYTHON_INSTALL_DIR": str(gen / "python"), "UV_PYTHON_PREFERENCE": "only-managed",
               "UV_NO_MODIFY_PATH": "1", "UV_LINK_MODE": "copy"}
    for d in ("uv-tools", "python"):
        (gen / d).mkdir(exist_ok=True)
        _own(gen / d, as_user)
    _own(gen / "bin", as_user)
    _run([uv, "python", "install", CLI_PYTHON], env=cli_env, run=run, as_user=as_user)
    _run([uv, "tool", "install", "--python", CLI_PYTHON, f"git+{CANOPY_CLI_REPO}@{sha}"], env=cli_env, run=run,
         as_user=as_user)
    if not os.path.lexists(gen / "bin" / "canopy"):
        raise BuildError("uv tool install put no canopy on bin/")


def check_starts(bins: pathlib.Path, version: str, env: dict, *, run=subprocess.run) -> None:
    """Does this Claude Code work, before anyone's turn runs on it? BuildError when it does not.
    As the build user, like every other step: it is somebody else's program."""
    res = None
    for _attempt in range(2):   # a busy box is not a bad release
        with contextlib.suppress(subprocess.TimeoutExpired):
            # -c, not this file's path: the build user need not be able to read where it is installed.
            res = run([sys.executable, "-I", "-c", START_CHECK, str(bins), version],
                      env={**env, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}, cwd="/",
                      capture_output=True, text=True, timeout=90)
            if res.returncode == 0:
                return
    said = ((res.stderr or res.stdout or "").strip().splitlines() or [""])[-1][:200] if res else "timed out"
    raise BuildError(f"Claude Code {version} did not pass its start check, so the machine keeps the one it has: {said}")


#: Run by `check_starts` as `python -c`: argv = the bin folder, the version it should be. Asks the CLI
#: its version, then opens a session through the ACP adapter as a turn does, in an empty folder.
#: That needs no sign-in and sends no prompt.
START_CHECK = r"""
import json, os, select, subprocess, sys, tempfile, time
bins, want = sys.argv[1:3]
claude = os.path.join(bins, "claude")
said = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=30)
if said.returncode or said.stdout.split()[:1] != [want]:
    sys.exit("`claude --version` said %r (exit %s)" % (said.stdout.strip()[:80], said.returncode))
if not os.path.exists(os.path.join(bins, "claude-agent-acp")):
    sys.exit(0)   # a machine's first bootstrap installs its adapter later
with tempfile.TemporaryDirectory() as cwd, tempfile.TemporaryFile() as log:
    p = subprocess.Popen([os.path.join(bins, "claude-agent-acp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=log, cwd=cwd, env={**os.environ, "CLAUDE_CODE_EXECUTABLE": claude})
    deadline, buf = time.time() + 40, b""

    def ask(n, method, params):
        global buf
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}).encode() + b"\n")
        p.stdin.flush()
        while time.time() < deadline:
            line, sep, rest = buf.partition(b"\n")
            if sep:
                buf = rest
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == n and "method" not in msg:
                    if "result" not in msg:
                        sys.exit("%s failed: %s" % (method, json.dumps(msg.get("error"))[:160]))
                    return msg["result"]
                continue
            if select.select([p.stdout], [], [], 1)[0]:
                got = os.read(p.stdout.fileno(), 65536)
                if not got:
                    sys.exit("the ACP adapter stopped during %s" % method)
                buf += got
        sys.exit("no answer to %s" % method)

    try:
        ask(0, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        if not ask(1, "session/new", {"cwd": cwd, "mcpServers": []}).get("sessionId"):
            sys.exit("session/new opened no session")
    finally:
        p.kill()
        p.wait()
"""


#: What a RUNNER user takes from the generation (`tools/`, first on its PATH): everything but
#: the canopy CLI, which a runner keeps in step with its own canopy plugin, and canopy-repo-worktree,
#: which it installs itself. A turn user, which has neither, takes all of `bin/`.
RUNNER_TOOLS = ("claude", "claude-agent-acp", "tsx", "uv", "uvx", "gog")


def link_runner_tools(gen: pathlib.Path) -> None:
    tools = gen / "tools"
    tools.mkdir(exist_ok=True)
    for exe in RUNNER_TOOLS:
        if not os.path.lexists(gen / "bin" / exe):
            raise BuildError(f"no {exe} in bin/ to put in tools/")
        (tools / exe).symlink_to(f"../bin/{exe}")


def install_browsers(prefix: pathlib.Path, gen: pathlib.Path, versions: set[str], env: dict,
                     *, run=subprocess.run, as_user=None) -> list[str]:
    """Each pinned Playwright's chromium + headless shell + ffmpeg into PREFIX/ms-playwright, with
    the generation's own node. A version that fails is reported, never fatal: its turns fall back."""
    browsers = prefix / "ms-playwright"
    browsers.mkdir(mode=0o755, exist_ok=True)
    if as_user:
        # The build user writes the browsers; lock_down hands them back to root afterwards.
        for dirpath, dirnames, filenames in os.walk(browsers):
            for name in [*dirnames, *filenames, None]:
                os.lchown(os.path.join(dirpath, name) if name else dirpath, *as_user)
    pw_env = {**env, "PLAYWRIGHT_BROWSERS_PATH": str(browsers), "PLAYWRIGHT_SKIP_BROWSER_GC": "1",
              "PATH": f"{gen / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"}
    failed = []
    for v in sorted(versions):
        try:
            _run(["npm", "exec", "--yes", f"--package=playwright@{v}", "--", "playwright", "install",
                  "chromium", "chromium-headless-shell", "ffmpeg"], env=pw_env, run=run, timeout=1800,
                 as_user=as_user)
        except (BuildError, OSError, subprocess.SubprocessError) as exc:
            _log(f"playwright {v}: {exc}")
            failed.append(v)
    return failed


_APT_INSTALL = re.compile(r"apt-get install -y --no-install-recommends ([a-z0-9][a-z0-9 .+-]*)")
_DEB_NAME = re.compile(r"[a-z0-9][a-z0-9.+-]{0,80}")


def browser_system_packages(gen: pathlib.Path, versions: set[str], env: dict, *, run=subprocess.run) -> set[str]:
    """The Ubuntu packages each pinned Playwright's chromium needs, from its own `install-deps
    --dry-run` (run as the build user). Only package NAMES come back: root runs apt-get with them
    itself and never runs Playwright's command. Without these a browser starts and dies on a
    missing libatk, which is why runners had taken to unpacking .debs into their homes."""
    pw_env = {**env, "PATH": f"{gen / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"}
    names: set[str] = set()
    for v in sorted(versions):
        res = run(["npm", "exec", "--yes", f"--package=playwright@{v}", "--", "playwright", "install-deps",
                   "--dry-run", "chromium", "chromium-headless-shell"],
                  env=pw_env, capture_output=True, text=True, timeout=600)
        m = _APT_INSTALL.search(res.stdout or "")
        if res.returncode != 0 or not m:
            _log(f"playwright {v}: no install-deps list")
            continue
        names |= {n for n in m.group(1).split() if _DEB_NAME.fullmatch(n)}
    return names


#: What agents' own tools need from Ubuntu, besides the browsers' libraries. Java runs CommCare's
#: command-line checker, which opens a released app the way a phone would. ffmpeg (with ffprobe) cuts,
#: joins and samples the videos agents render; the one Playwright downloads only records a page.
#: poppler-utils (pdftotext, pdftoppm) reads a PDF, Claude Code's own Read included. bzip2 opens the
#: .tar.bz2 archives some tools ship as. python3-pytest and python3-yaml make `python3 -m pytest` run
#: an agent repo's tests; a repo with needs of its own runs them through uv.
TOOL_PACKAGES = frozenset({"bzip2", "default-jre-headless", "ffmpeg", "poppler-utils", "python3-pytest",
                           "python3-yaml"})


def box_packages(conf: dict, gen: pathlib.Path, pins: set[str], env: dict, *, run=subprocess.run) -> set[str]:
    """Every Ubuntu package this box should have: the browsers' libraries and what agents' tools
    need. None on a sensitive-data box (`browsers: false`), which stays as small as it can."""
    if conf.get("browsers") is False:
        return set()
    return TOOL_PACKAGES | (browser_system_packages(gen, pins, env, run=run) if pins else set())


def install_system_packages(names: set[str], *, run=subprocess.run) -> list[str]:
    """ROOT: apt-get install the packages not yet installed. -> what it could not install."""
    missing = sorted(n for n in names if run(["dpkg-query", "-W", "-f=${Status}", n], capture_output=True,
                                              text=True).stdout.strip() != "install ok installed")
    if not missing:
        return []
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive", "LANG": "C.UTF-8"}
    argv = ["apt-get", "install", "-y", "-qq", "--no-install-recommends", *missing]
    if run(argv, env=env, capture_output=True, text=True, timeout=1800).returncode == 0:
        return []
    run(["apt-get", "update", "-qq"], env=env, capture_output=True, text=True, timeout=600)
    if run(argv, env=env, capture_output=True, text=True, timeout=1800).returncode == 0:
        return []
    return missing


# ── read-only, and proved so ────────────────────────────────────────────────

def lock_down(root: pathlib.Path, *, chown: bool = True) -> None:
    """root:root, readable, nothing group/other-writable, no setuid. Symlinks are never followed.

    Checked BEFORE anything is chowned: a file with a hard link OUTSIDE the tree, or anything that
    is not a file, folder or symlink, stops it. The build user cannot then have linked a file of
    root's in here for this pass to re-permission (protected_hardlinks forbids it anyway; this does
    not rely on that). Links within the tree are fine: esbuild's and Claude Code's installers make
    them. uv copies rather than links (UV_LINK_MODE=copy), so nothing links into its cache."""
    entries, seen = [], {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [*dirnames, *filenames, None]:
            p = os.path.join(dirpath, name) if name else dirpath
            st = os.lstat(p)
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                raise BuildError(f"{p}: not a file, folder or symlink")
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                seen[(st.st_dev, st.st_ino)] = (seen.get((st.st_dev, st.st_ino), (0, p))[0] + 1, p)
            entries.append((p, st))
    for (dev, ino), (count, p) in seen.items():
        if count != os.lstat(p).st_nlink:
            raise BuildError(f"{p}: hard-linked to a file outside the shared tree")
    for p, st in entries:
        if chown and (st.st_uid or st.st_gid):
            os.lchown(p, 0, 0)
        if stat.S_ISLNK(st.st_mode):
            continue
        mode = stat.S_IMODE(st.st_mode)
        fixed = (mode & ~0o7022) | (0o755 if stat.S_ISDIR(st.st_mode) else 0o444)
        if stat.S_ISREG(st.st_mode) and mode & 0o100:
            fixed |= 0o555
        if fixed != mode or (chown and (st.st_uid or st.st_gid)):
            os.chmod(p, fixed)


def audit(root: pathlib.Path, *, uid: int = 0) -> list[str]:
    """Every path under root that another user could change, or that root does not own. [] = ok."""
    bad = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [*dirnames, *filenames, None]:
            p = os.path.join(dirpath, name) if name else dirpath
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                if st.st_uid != uid:
                    bad.append(f"{p}: owned by uid {st.st_uid}")
                continue
            if st.st_uid != uid:
                bad.append(f"{p}: owned by uid {st.st_uid}")
            elif st.st_mode & 0o022:
                bad.append(f"{p}: writable by group/other")
            elif st.st_mode & 0o6000:
                bad.append(f"{p}: setuid/setgid")
            if len(bad) >= 20:
                return bad
    return bad


# ── generations ─────────────────────────────────────────────────────────────

def current_gen(prefix: pathlib.Path) -> pathlib.Path | None:
    link = prefix / "current"
    try:
        target = os.readlink(link)
    except OSError:
        return None
    gen = (prefix / target).resolve()
    if gen.parent != (prefix / "gens").resolve() or not _GEN_ID.fullmatch(gen.name):
        return None
    if not (gen / "manifest.json").is_file() or (gen / ".incomplete").exists():
        return None
    return gen


def read_manifest(gen: pathlib.Path | None) -> dict:
    if gen is None:
        return {}
    try:
        return json.loads((gen / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}


def publish(prefix: pathlib.Path, gen: pathlib.Path) -> None:
    """`current` -> gen, in one rename: a reader sees the old generation or the new, never neither."""
    tmp = prefix / f".current.{os.getpid()}"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)
    os.symlink(os.path.relpath(gen, prefix), tmp)
    os.replace(tmp, prefix / "current")


def generations_running(prefix: pathlib.Path, *, proc: pathlib.Path = pathlib.Path("/proc")) -> set[str] | None:
    """The generations a process on this machine was started from (its program or its command line
    is in one: every turn's Claude Code or adapter is); None when that cannot be known."""
    pattern = re.compile(re.escape(f"{prefix}/gens/") + r"([^/\s\0]+)/")
    found: set[str] = set()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return None
    if not pids:
        return None
    for pid in pids:
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            try:
                found.update(pattern.findall((proc / pid / "cmdline").read_text(errors="replace")))
                found.update(pattern.findall(os.readlink(proc / pid / "exe")))
            except PermissionError:
                return None
    return found


def prune_generations(prefix: pathlib.Path, keep: int = KEEP_GENERATIONS, *,
                      running=None) -> list[str]:
    """Remove all but the newest `keep` generations and any a running turn was started from: its
    tools would go from under it."""
    gens = prefix / "gens"
    if not gens.is_dir():
        return []
    cur = current_gen(prefix)
    complete = sorted((g for g in gens.iterdir() if _GEN_ID.fullmatch(g.name)
                       and not (g / ".incomplete").exists()), key=lambda g: g.name, reverse=True)
    keep_set = {cur.name} if cur else set()
    for g in complete:
        if len(keep_set) >= keep:
            break
        keep_set.add(g.name)
    if any(g.name not in keep_set for g in complete):
        in_use = (running or generations_running)(prefix)
        keep_set |= {g.name for g in complete} if in_use is None else in_use
    removed = []
    for g in gens.iterdir():
        if g.name in keep_set:
            continue
        if (g / ".incomplete").exists() or _GEN_ID.fullmatch(g.name):
            shutil.rmtree(g, ignore_errors=True)
            removed.append(g.name)
    return removed


def prune_browsers(prefix: pathlib.Path, *, now: float | None = None,
                   days: int = BROWSER_UNUSED_DAYS) -> list[str]:
    """Browser builds whose files nobody has read for `days` go (Playwright's own GC is off)."""
    browsers = prefix / "ms-playwright"
    if not browsers.is_dir():
        return []
    cutoff = (now or time.time()) - days * 86400
    removed = []
    for d in browsers.iterdir():
        if not d.is_dir() or d.is_symlink():
            continue
        newest = 0.0
        for dirpath, _dirs, files in os.walk(d):
            for f in files:
                with contextlib.suppress(OSError):
                    st = os.lstat(os.path.join(dirpath, f))
                    newest = max(newest, st.st_atime, st.st_mtime)
        if newest and newest < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
    return removed


def build_env(prefix: pathlib.Path) -> dict:
    """The build user's environment: its own HOME and caches under .build/, nothing inherited."""
    b = prefix / ".build"
    return {
        "HOME": str(b / "home"), "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "LANG": "C.UTF-8", "npm_config_cache": str(b / "npm-cache"), "npm_config_update_notifier": "false",
        "UV_CACHE_DIR": str(b / "uv-cache"), "XDG_CACHE_HOME": str(b / "xdg-cache"),
        "XDG_DATA_HOME": str(b / "xdg-data"), "XDG_CONFIG_HOME": str(b / "xdg-config"),
        "DO_NOT_TRACK": "1", "DISABLE_AUTOUPDATER": "1",
    }


def build(prefix: pathlib.Path = PREFIX, *, conf: dict | None = None, run=subprocess.run, http=_http,
          playwright=None, chown: bool = True, force: bool = False, now: float | None = None) -> dict:
    """One pass: resolve versions; build a generation if they moved; browsers; prune. -> status."""
    now = now or time.time()
    prefix.mkdir(mode=0o755, parents=True, exist_ok=True)
    b = prefix / ".build"          # the build user's HOME and caches
    b.mkdir(mode=0o700, exist_ok=True)
    os.chmod(b, 0o700)
    mine = prefix / ".root"        # root's alone: the lock and downloads, never the build user's
    mine.mkdir(mode=0o700, exist_ok=True)
    os.chmod(mine, 0o700)
    if chown:
        os.lchown(mine, 0, 0)
    env = build_env(prefix)
    for k in ("HOME", "npm_config_cache", "UV_CACHE_DIR", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        pathlib.Path(env[k]).mkdir(parents=True, exist_ok=True)
    status: dict = {"at": int(now), "ok": False, "built": None, "current": None, "errors": []}
    as_user = ensure_build_user(run) if chown else None
    if as_user:
        for k in ("HOME", "npm_config_cache", "UV_CACHE_DIR", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
            for dirpath, dirnames, filenames in os.walk(env[k]):
                for name in [*dirnames, *filenames, None]:
                    os.lchown(os.path.join(dirpath, name) if name else dirpath, *as_user)
        os.lchown(b, *as_user)
    brun = as_build_user(run, as_user)
    with open(mine / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            status["errors"].append("another build is running")
            return status
        try:
            conf = conf if conf is not None else load_conf(_here())
            cur = current_gen(prefix)
            held = read_manifest(cur).get("versions") or {}
            versions = resolve_versions(conf, run=brun, http=http, env=env, now=now,
                                        have=str(held.get("claude_code") or ""))
            if force or held != versions:
                gen = build_generation(prefix, versions, env, run=brun, http=http, chown=chown, now=now,
                                       as_user=as_user, kill=lambda: _kill_build_user(run, as_user))
                publish(prefix, gen)
                status["built"] = gen.name
                cur = gen
                _log(f"published {gen.name}: " + ", ".join(f"{k} {v}" for k, v in versions.items()))
            status["current"] = cur.name
            # `browsers: false`: a sensitive-data box (`cloud_runner._shared_env_files`).
            pins = (set() if conf.get("browsers") is False
                    else set(playwright if playwright is not None else pinned_playwright_versions()))
            # What the repos' own tests run with. A pin no Playwright release answers is theirs, not a fault here.
            extra = (repo_playwright_versions() - pins
                     if playwright is None and conf.get("browsers") is not False else set())
            pins |= extra
            failed = install_browsers(prefix, cur, pins, env, run=brun, as_user=as_user) if pins else []
            _kill_build_user(run, as_user)
            if as_user:
                # Box-wide, so root's: the libraries the browsers load (libatk, libgbm, fonts …) and Java.
                needed = box_packages(conf, cur, pins, env, run=brun)
                _kill_build_user(run, as_user)
                unmet = install_system_packages(needed, run=run)
                if unmet:
                    status["errors"].append(f"system packages not installed: {', '.join(unmet[:10])}")
            if (prefix / "ms-playwright").exists():
                lock_down(prefix / "ms-playwright", chown=chown)
            status["browsers"] = sorted(pins - set(failed))
            if set(failed) - extra:
                status["errors"].append(f"playwright browsers failed: {', '.join(sorted(set(failed) - extra))}")
            status["pruned"] = prune_generations(prefix) + prune_browsers(prefix, now=now)
            status["ok"] = not status["errors"]
        except (BuildError, OSError, subprocess.SubprocessError) as exc:
            status["errors"].append(str(exc)[:500])
            _log(f"build failed: {exc}")
        finally:
            write_status(prefix, status)
    return status


def build_generation(prefix: pathlib.Path, versions: dict, env: dict, *, run=subprocess.run, http=_http,
                     chown: bool = True, now: float | None = None, as_user=None, kill=None) -> pathlib.Path:
    key = hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest()[:12]
    gens = prefix / "gens"
    gens.mkdir(mode=0o755, exist_ok=True)
    # Never an existing folder: the same versions rebuilt in the same second would otherwise
    # name (and so replace) the generation that is current.
    t = int(now or time.time())
    while (gens / (time.strftime("%Y%m%dT%H%M%S", time.gmtime(t)) + "-" + key)).exists():
        t += 1
    gen_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime(t)) + "-" + key
    gen = gens / gen_id
    gen.mkdir(mode=0o755)
    (gen / ".incomplete").write_text("")
    (gen / "bin").mkdir()
    try:
        install_repo_worktree(gen)
        with tempfile.TemporaryDirectory(dir=prefix / ".root") as tmp:
            work = pathlib.Path(tmp)
            install_uv(gen, versions["uv"], work, http=http)
            install_gog(gen, versions["gog"], work, http=http)
            install_node_packages(gen, versions, env, run=run, as_user=as_user)
            install_canopy_cli(gen, versions["canopy_cli"], env, run=run, as_user=as_user)
            link_runner_tools(gen)
            check_starts(gen / "bin", versions["claude_code"], env, run=run)
        manifest = {"id": gen_id, "built_at": int(now or time.time()), "versions": versions,
                    "bin": sorted(p.name for p in (gen / "bin").iterdir())}
        (gen / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n")
        if kill:
            kill()     # nothing the build user started may still be writing when root takes it over
        (gen / ".incomplete").unlink()
        lock_down(gen, chown=chown)
        bad = audit(gen, uid=0 if chown else os.getuid())
        if bad:
            raise BuildError("generation failed its audit: " + "; ".join(bad[:5]))
    except BaseException:
        # Left marked, never made current; the next pass's prune removes it.
        with contextlib.suppress(OSError):
            os.chmod(gen, 0o755)
            (gen / ".incomplete").write_text("")
        raise
    return gen


def write_status(prefix: pathlib.Path, status: dict) -> None:
    tmp = prefix / f".status.{os.getpid()}"
    tmp.write_text(json.dumps(status, indent=1) + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, prefix / "status.json")


def check(prefix: pathlib.Path = PREFIX, *, uid: int = 0) -> tuple[bool, str]:
    """Is there a current generation, whole and read-only? (ok, one line)"""
    gen = current_gen(prefix)
    if gen is None:
        return False, f"no current generation under {prefix}"
    bad = audit(gen, uid=uid)
    if bad:
        return False, f"{gen.name} fails its audit: {bad[0]}"
    m = read_manifest(gen).get("versions") or {}
    return True, f"{gen.name}: " + ", ".join(f"{k} {v}" for k, v in sorted(m.items()))


def turn_env(prefix: pathlib.Path = PREFIX) -> dict:
    """What a turn's environment gains from the shared toolchain ({} = none published)."""
    gen = current_gen(prefix)
    if gen is None:
        return {}
    out = {"CANOPY_SHARED_ENV": str(gen), "CANOPY_SHARED_BIN": str(gen / "bin")}
    if (prefix / "ms-playwright").is_dir():
        out["PLAYWRIGHT_BROWSERS_PATH"] = str(prefix / "ms-playwright")
        out["PLAYWRIGHT_SKIP_BROWSER_GC"] = "1"
    return out


# ── units ───────────────────────────────────────────────────────────────────

SERVICE = """[Unit]
Description=Canopy shared toolchain: build {prefix} (root-owned, read-only)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Environment=CANOPY_SHARED_ENV_SHA={sha}
ExecStart=/usr/bin/python3 {path} --build
Nice=10
IOSchedulingClass=idle
TimeoutStartSec=3600
"""

TIMER = """[Unit]
Description=Canopy shared toolchain: rebuild when its inputs move

[Timer]
OnBootSec=3min
OnUnitActiveSec=1h
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
"""


def _here() -> pathlib.Path:
    return pathlib.Path(os.path.abspath(__file__)).parent


def install(*, run=subprocess.run, unit_dir: pathlib.Path | None = None, prefix: pathlib.Path = PREFIX) -> bool:
    """ROOT: write canopy-shared-env.{service,timer} for this file and start the timer. Idempotent;
    a changed file, or a changed pin beside it (CONF_NAME), starts a build now rather than at the
    next tick."""
    unit_dir = unit_dir or UNIT_DIR
    here = os.path.abspath(__file__)
    digest = hashlib.sha256(pathlib.Path(here).read_bytes())
    with contextlib.suppress(OSError):
        digest.update((_here() / CONF_NAME).read_bytes())
    sha = digest.hexdigest()
    units = {"canopy-shared-env.service": SERVICE.format(prefix=prefix, sha=sha, path=here),
             "canopy-shared-env.timer": TIMER}
    changed = False
    for name, text in units.items():
        path = unit_dir / name
        try:
            same = path.read_text() == text
        except OSError:
            same = False
        if not same:
            path.write_text(text)
            changed = True
    if changed:
        run(["systemctl", "daemon-reload"], capture_output=True)
    run(["systemctl", "enable", "--now", "--no-block", "canopy-shared-env.timer"], capture_output=True)
    if changed or current_gen(prefix) is None:
        run(["systemctl", "start", "--no-block", "canopy-shared-env.service"], capture_output=True)
    return changed


def main(argv: list[str]) -> int:
    op = argv[0] if argv else "--check"
    if op == "--check":
        ok, line = check(PREFIX, uid=0 if os.geteuid() == 0 else os.getuid())
        print(line)
        return 0 if ok else 1
    if op == "--env":
        print(json.dumps(turn_env(PREFIX), indent=1))
        return 0
    if op in ("--claude-version", "--start-check"):
        # For bootstrap_agents.sh, on a machine that keeps its own Claude Code.
        try:
            if op == "--claude-version":
                print(choose_claude(packaged_claude_conf(_here()), argv[1] if len(argv) > 1 else ""))
            else:
                check_starts(pathlib.Path(argv[1]), argv[2], dict(os.environ))
        except (BuildError, OSError, subprocess.SubprocessError) as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0
    if os.geteuid() != 0 and "--unprivileged" not in argv:
        print("canopy-shared-env builds as root (use --unprivileged with CANOPY_SHARED_PREFIX to try it)",
              file=sys.stderr)
        return 2
    if op == "--install":
        install()
        return 0
    if op == "--build":
        status = build(PREFIX, chown=os.geteuid() == 0, force="--force" in argv)
        print(json.dumps(status, indent=1))
        return 0 if status.get("ok") else 1
    print(f"unknown: {op}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
