"""The box's shared toolchain (shared_env.py), and what runners and turn users take from it.

One root-owned, read-only copy of uv, gog, Claude Code, the ACP adapter, tsx, the canopy CLI and
Playwright's browsers, instead of one in every runner's home; a turn run as its agent's own user
(turn_broker.py) gets them, and the runner's plugins, without seeing the runner's home."""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tarfile
import time

import pytest
import turn_farm
import turn_names
import turn_upkeep

EC2 = pathlib.Path(__file__).resolve().parent.parent
VERSIONS = {"uv": "0.14.0", "gog": "v0.49.0", "claude_code": "2.1.352", "acp_adapter": "0.109.1",
            "tsx": "4.23.16", "canopy_cli": "a" * 40, "cli_python": "3.13"}


def _load(name):
    spec = importlib.util.spec_from_file_location(name, EC2 / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def se():
    return _load("shared_env")


@pytest.fixture
def tb():
    return _load("turn_broker")


# ── a fake world: GitHub releases, npm, uv ──────────────────────────────────

def _tarball(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _releases(hours_out: dict, *, latest: str = "", gone=(), now: float | None = None) -> str:
    """What `npm view … versions time dist-tags --json` says of releases that came out so long ago."""
    now = now or time.time()
    out = {v: time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - h * 3600)) for v, h in hours_out.items()}
    offered = [v for v in hours_out if v not in gone]
    return json.dumps({"versions": offered, "time": {"created": "2025-01-01T00:00:00.000Z", **out},
                       "dist-tags": {"latest": latest or offered[-1]}})


class World:
    def __init__(self, se, *, gog_sum_ok=True):
        a = se.arch()
        self.uv = _tarball({f"uv-{a['uv']}/uv": b"#!/bin/sh\n", f"uv-{a['uv']}/uvx": b"#!/bin/sh\n"})
        self.gog_name = f"gogcli_0.49.0_{a['gog']}.tar.gz"
        self.gog = _tarball({"./gog": b"#!/bin/sh\n"})
        self.gog_sum = hashlib.sha256(self.gog).hexdigest() if gog_sum_ok else "0" * 64
        self.uv_name = f"uv-{a['uv']}.tar.gz"
        self.calls: list = []
        self.fail: str = ""

    def http(self, url, timeout=60):
        if url.endswith("astral-sh/uv/releases/latest"):
            return json.dumps({"tag_name": VERSIONS["uv"]}).encode()
        if url.endswith("steipete/gogcli/releases/latest"):
            return json.dumps({"tag_name": VERSIONS["gog"]}).encode()
        if url.endswith(self.uv_name):
            return self.uv
        if url.endswith(self.uv_name + ".sha256"):
            return f"{hashlib.sha256(self.uv).hexdigest()}  {self.uv_name}\n".encode()
        if url.endswith(self.gog_name):
            return self.gog
        if url.endswith("checksums.txt"):
            return f"{self.gog_sum}  {self.gog_name}\n".encode()
        raise AssertionError(f"unexpected url {url}")

    def run(self, argv, **kw):
        self.calls.append((list(argv), {k: v for k, v in kw.items() if k in ("user", "group")}))
        argv = [str(a) for a in argv]
        if self.fail and self.fail in " ".join(argv):
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        if argv[:2] == ["npm", "view"]:
            out = VERSIONS["tsx"] if argv[2] == "tsx" else _releases({VERSIONS["claude_code"]: 72})
            return subprocess.CompletedProcess(argv, 0, out + "\n", "")
        if argv[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(argv, 0, f"{VERSIONS['canopy_cli']}\tHEAD\n", "")
        if argv[:2] == ["npm", "install"]:
            node = pathlib.Path(argv[argv.index("--prefix") + 1])
            bins = node / "node_modules" / ".bin"
            bins.mkdir(parents=True)
            for exe in ("claude", "claude-agent-acp", "tsx"):
                (bins / exe).write_text("#!/bin/sh\n")
                (bins / exe).chmod(0o755)
        if len(argv) > 2 and argv[1:3] == ["tool", "install"]:
            canopy = pathlib.Path(kw["env"]["UV_TOOL_BIN_DIR"]) / "canopy"
            canopy.write_text("#!/bin/sh\n")
            canopy.chmod(0o755)
        return subprocess.CompletedProcess(argv, 0, "", "")


def _build(se, tmp_path, world, **kw):
    kw.setdefault("conf", {"adapter_version": VERSIONS["acp_adapter"]})
    kw.setdefault("playwright", set())
    return se.build(tmp_path / "shared", run=world.run, http=world.http, chown=False, **kw)


# ── building ─────────────────────────────────────────────────────────────────

def test_a_build_publishes_one_whole_read_only_generation(se, tmp_path):
    world = World(se)
    status = _build(se, tmp_path, world)
    assert status["ok"] and status["built"] and status["current"] == status["built"]
    prefix = tmp_path / "shared"
    gen = se.current_gen(prefix)
    assert gen is not None and gen.name == status["built"]
    versions = se.read_manifest(gen)["versions"]
    assert versions.pop("repo_worktree") and versions == VERSIONS
    assert sorted(os.listdir(gen / "bin")) == ["canopy", "canopy-repo-worktree", "claude", "claude-agent-acp", "gog",
                                               "tsx", "uv", "uvx"]
    # A runner takes everything but the canopy CLI, which it keeps in step with its own plugin, and
    # canopy-repo-worktree, which it installs itself.
    assert sorted(os.listdir(gen / "tools")) == sorted(se.RUNNER_TOOLS)
    assert "canopy" not in os.listdir(gen / "tools")
    assert se.audit(gen, uid=os.getuid()) == []
    assert json.loads((prefix / "status.json").read_text())["ok"] is True
    # Every package manager and install script ran through the build runner, none as root.
    assert any(c[0][:2] == ["npm", "install"] for c in world.calls)


def test_a_build_told_no_browsers_installs_none(se, tmp_path):
    world = World(se)
    status = _build(se, tmp_path, world, playwright={"1.59.1"},
                    conf={"adapter_version": VERSIONS["acp_adapter"], "browsers": False})
    assert status["ok"] and status["browsers"] == []
    assert not any("playwright" in " ".join(map(str, argv)) for argv, _kw in world.calls)


def test_same_versions_build_nothing(se, tmp_path):
    world = World(se)
    first = _build(se, tmp_path, world)
    world.calls.clear()
    again = _build(se, tmp_path, world)
    assert again["ok"] and again["built"] is None and again["current"] == first["built"]
    assert not any(c[0][:2] == ["npm", "install"] for c in world.calls)


def test_a_failed_build_leaves_the_current_generation_alone(se, tmp_path):
    world = World(se)
    first = _build(se, tmp_path, world)
    world.fail = "tool install"
    status = _build(se, tmp_path, world, force=True)
    assert not status["ok"] and "uv tool install" in status["errors"][0]
    assert se.current_gen(tmp_path / "shared").name == first["built"]
    # The broken one is marked and never current; the next pass removes it.
    broken = [g for g in (tmp_path / "shared" / "gens").iterdir() if (g / ".incomplete").exists()]
    assert broken
    world.fail = ""
    _build(se, tmp_path, world, force=True)
    assert not any((g / ".incomplete").exists() for g in (tmp_path / "shared" / "gens").iterdir())


def test_a_download_that_does_not_match_its_checksum_is_never_published(se, tmp_path):
    status = _build(se, tmp_path, World(se, gog_sum_ok=False))
    assert not status["ok"] and "checksum" in status["errors"][0]
    assert se.current_gen(tmp_path / "shared") is None


def test_no_pinned_adapter_no_build(se, tmp_path):
    status = _build(se, tmp_path, World(se), conf={})
    assert not status["ok"] and "ACP adapter" in status["errors"][0]


def test_as_root_every_command_runs_as_the_build_user(se):
    seen = []

    def run(argv, **kw):
        seen.append(kw)
        return subprocess.CompletedProcess(argv, 0, "", "")
    se.as_build_user(run, (990, 991))(["npm", "view", "x"], capture_output=True)
    assert seen == [{"user": 990, "group": 991, "extra_groups": [], "capture_output": True}]
    assert se.as_build_user(run, None) is run


def test_only_two_generations_are_kept(se, tmp_path, monkeypatch):
    monkeypatch.setattr(se, "generations_running", lambda prefix: set())
    world = World(se)
    names = [_build(se, tmp_path, world, force=True, now=1_800_000_000 + i * 10)["built"] for i in range(4)]
    left = sorted(p.name for p in (tmp_path / "shared" / "gens").iterdir())
    assert left == sorted(names[-2:])
    assert se.current_gen(tmp_path / "shared").name == names[-1]


@pytest.mark.parametrize("running, kept", [("oldest", {0, 2, 3}), (None, {0, 1, 2, 3})])
def test_a_generation_a_turn_runs_from_is_kept(se, tmp_path, monkeypatch, running, kept):
    monkeypatch.setattr(se, "generations_running", lambda prefix: None)   # cannot be known: keep all
    world = World(se)
    names = [_build(se, tmp_path, world, force=True, now=1_800_000_000 + i * 10)["built"] for i in range(4)]
    se.prune_generations(tmp_path / "shared", running=lambda p: {names[0]} if running else None)
    assert {p.name for p in (tmp_path / "shared" / "gens").iterdir()} == {names[i] for i in kept}


def test_the_generations_running_are_read_from_processes(se, tmp_path):
    prefix, proc = tmp_path / "shared", tmp_path / "proc"
    for pid, exe, cmd in (("10", prefix / "gens" / "G1" / "node" / "bin" / "node", "node\0x"),
                          ("11", "/usr/bin/python3", f"python3\0{prefix}/gens/G2/bin/canopy\0mcp"),
                          ("12", "/usr/bin/bash", "bash")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "exe").symlink_to(exe)
        (proc / pid / "cmdline").write_text(cmd)
    (proc / "13").mkdir()                                         # one that has just ended
    assert se.generations_running(prefix, proc=proc) == {"G1", "G2"}
    assert se.generations_running(prefix, proc=tmp_path / "none") is None


# ── read-only, and proved so ────────────────────────────────────────────────

def test_lock_down_takes_write_and_setuid_away_and_keeps_exec(se, tmp_path):
    root = tmp_path / "t"
    (root / "d").mkdir(parents=True)
    f, x = root / "d" / "f", root / "d" / "x"
    f.write_text("a")
    x.write_text("b")
    os.chmod(f, 0o666)
    try:
        os.chmod(x, 0o4777)
    except PermissionError:
        pytest.skip("this process may not make a setuid file (an agent's turn on a runner box); CI can")
    os.chmod(root / "d", 0o777)
    assert se.audit(root, uid=os.getuid())          # writable by others: found
    se.lock_down(root, chown=False)
    assert stat.S_IMODE(f.stat().st_mode) == 0o644
    assert stat.S_IMODE(x.stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "d").stat().st_mode) == 0o755
    assert se.audit(root, uid=os.getuid()) == []


def test_a_file_hard_linked_from_outside_the_tree_stops_it(se, tmp_path):
    root = tmp_path / "t"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("root's")
    os.link(outside, root / "planted")
    with pytest.raises(se.BuildError, match="outside the shared tree"):
        se.lock_down(root, chown=False)
    os.unlink(outside)
    # Links within the tree are an installer's business (esbuild makes them): fine.
    os.link(root / "planted", root / "twin")
    se.lock_down(root, chown=False)


def test_a_fifo_stops_it(se, tmp_path):
    root = tmp_path / "t"
    root.mkdir()
    os.mkfifo(root / "p")
    with pytest.raises(se.BuildError, match="not a file"):
        se.lock_down(root, chown=False)


def test_check_says_what_is_current(se, tmp_path):
    assert se.check(tmp_path / "none", uid=os.getuid())[0] is False
    _build(se, tmp_path, World(se))
    ok, line = se.check(tmp_path / "shared", uid=os.getuid())
    assert ok and "claude_code 2.1.352" in line


# ── browsers ─────────────────────────────────────────────────────────────────

def test_pinned_playwright_versions_are_read_as_versions_only(se, tmp_path):
    home = tmp_path / "home" / "cu-dimagi"
    pkg = home / ".claude/plugins/cache/ace/ace/1.0/node_modules/playwright-core/package.json"
    pkg.parent.mkdir(parents=True)
    pkg.write_text(json.dumps({"version": "1.59.1"}))
    other = home / ".claude/plugins/data/x/node-deps/h/node_modules/playwright-core/package.json"
    other.parent.mkdir(parents=True)
    other.write_text(json.dumps({"version": "1.59.1; touch planted"}))
    secret = tmp_path / "secret"
    secret.write_text("not json")
    planted = home / ".npm/_npx/z/node_modules/playwright-core/package.json"
    planted.parent.mkdir(parents=True)
    planted.symlink_to(secret)
    assert se.pinned_playwright_versions(str(tmp_path / "home" / "cu-*")) == {"1.59.1"}


def _lock(version):
    return json.dumps({"packages": {"node_modules/playwright-core": {"version": version}}}, indent=2)


def _checkout(home, name, path, text):
    f = home / "work/repos" / name / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


def test_the_browsers_the_checked_out_repos_test_with_are_installed_too(se, tmp_path):
    """A repo pins its own Playwright, and only the plugins' versions were on the machine: every
    session that ran that repo's browser tests found none and downloaded one."""
    home = tmp_path / "home/cu-dimagi"
    _checkout(home, "ada-1/web", "frontend/package-lock.json", _lock("1.61.0"))
    _checkout(home, "labs/ada-2", "requirements/dev.txt", "pytest==8\nplaywright==1.63.0\npytest-playwright==0.3.0\n")
    _checkout(home, "ada-3/tool", "package-lock.json", _lock("1.9.1"))
    _checkout(home, "ada-4/old", "package-lock.json", _lock("1.8.0"))       # past the newest three
    _checkout(home, "ada-5/planted", "package-lock.json", _lock("1.70.0; touch planted"))
    assert se.repo_playwright_versions(str(tmp_path / "home" / "cu-*")) == {"1.63.0", "1.61.0", "1.9.1"}


def test_a_repo_s_browsers_are_built_and_a_pin_with_no_release_is_not_a_fault(se, tmp_path, monkeypatch):
    monkeypatch.setattr(se, "pinned_playwright_versions", lambda: {"1.59.1"})
    monkeypatch.setattr(se, "repo_playwright_versions", lambda: {"1.61.0", "1.62.9"})
    asked = []

    def install(prefix, gen, versions, env, **kw):
        asked.extend(sorted(versions))
        return ["1.62.9"]

    monkeypatch.setattr(se, "install_browsers", install)
    status = _build(se, tmp_path, World(se), playwright=None)
    assert asked == ["1.59.1", "1.61.0", "1.62.9"]
    assert status["browsers"] == ["1.59.1", "1.61.0"] and status["errors"] == []


def test_browser_system_packages_are_names_root_installs_itself(se, tmp_path):
    out = ('sudo -- sh -c "apt-get update&& apt-get install -y --no-install-recommends '
           'libatk1.0-0t64 libgbm1 fonts-liberation"\n')
    asked = []

    def run(argv, **kw):
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, out, "")
    names = se.browser_system_packages(tmp_path, {"1.59.1"}, {"PATH": "/usr/bin"}, run=run)
    assert names == {"libatk1.0-0t64", "libgbm1", "fonts-liberation"}
    assert "--dry-run" in asked[0]
    installed = []

    def root_run(argv, **kw):
        if argv[0] == "dpkg-query":
            return subprocess.CompletedProcess(argv, 0, "install ok installed" if argv[-1] == "libgbm1" else "", "")
        installed.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert se.install_system_packages(names, run=root_run) == []
    assert installed == [["apt-get", "install", "-y", "-qq", "--no-install-recommends",
                          "fonts-liberation", "libatk1.0-0t64"]]


def test_a_box_gets_what_agents_tools_need_with_or_without_browsers_unless_it_is_kept_small(se, tmp_path):
    """ACE's check that a released CommCare app opens is a Java program; its video skills call ffmpeg.
    A PDF is read with poppler-utils. `python3 -m pytest` runs an agent repo's tests, which need yaml too."""
    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, "apt-get install -y --no-install-recommends libgbm1\n", "")
    env = {"PATH": "/usr/bin"}
    tools = {"bzip2", "default-jre-headless", "ffmpeg", "poppler-utils", "python3-pytest", "python3-yaml"}
    assert se.box_packages({}, tmp_path, set(), env, run=run) == tools
    assert se.box_packages({}, tmp_path, {"1.59.1"}, env, run=run) == tools | {"libgbm1"}
    assert se.box_packages({"browsers": False}, tmp_path, set(), env, run=run) == set()


def test_turn_env_points_at_the_published_generation(se, tmp_path):
    assert se.turn_env(tmp_path / "none") == {}
    _build(se, tmp_path, World(se))
    (tmp_path / "shared" / "ms-playwright").mkdir(exist_ok=True)
    env = se.turn_env(tmp_path / "shared")
    gen = se.current_gen(tmp_path / "shared")
    assert env["CANOPY_SHARED_BIN"] == str(gen / "bin")
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path / "shared" / "ms-playwright")
    assert env["PLAYWRIGHT_SKIP_BROWSER_GC"] == "1"


# ── its units ────────────────────────────────────────────────────────────────

def test_install_writes_the_units_and_builds_at_once_when_changed(se, tmp_path):
    ran = []

    def run(argv, **_kw):
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert se.install(run=run, unit_dir=tmp_path, prefix=tmp_path / "p") is True
    assert "ExecStart=/usr/bin/python3" in (tmp_path / "canopy-shared-env.service").read_text()
    assert "OnUnitActiveSec=" in (tmp_path / "canopy-shared-env.timer").read_text()
    assert ["systemctl", "enable", "--now", "--no-block", "canopy-shared-env.timer"] in ran
    assert ["systemctl", "start", "--no-block", "canopy-shared-env.service"] in ran


def test_a_changed_pin_builds_at_once_and_the_same_pin_does_not(se, tmp_path, monkeypatch):
    here = tmp_path / "here"
    here.mkdir()
    (here / "shared_env.py").write_text("# the script\n")
    monkeypatch.setattr(se, "__file__", str(here / "shared_env.py"))
    monkeypatch.setattr(se, "current_gen", lambda _prefix: tmp_path)
    start = ["systemctl", "start", "--no-block", "canopy-shared-env.service"]

    def built(pin):
        ran = []
        (here / se.CONF_NAME).write_text(json.dumps({"adapter_version": pin}))
        se.install(run=lambda argv, **_kw: ran.append(list(argv)), unit_dir=tmp_path, prefix=tmp_path / "p")
        return start in ran
    assert [built("1.0.0"), built("1.0.0"), built("1.0.1")] == [True, False, True]


def test_shared_env_is_stdlib_only():
    code = ("import importlib.util as u, sys; s = u.spec_from_file_location('m', sys.argv[1]); "
            "s.loader.exec_module(u.module_from_spec(s))")
    res = subprocess.run([sys.executable, "-I", "-S", "-c", code, str(EC2 / "shared_env.py")],
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


# ── runners ──────────────────────────────────────────────────────────────────

BOX = {"RUNNER_NAME": "cloud-ec2-9", "RUNNER_WORKSPACE": "dimagi", "RUNNERS": "tree:dimagi"}


def test_off_a_runner_runs_exactly_as_before(cloud_runner):
    [u] = cloud_runner.parse_runners("tree:dimagi", workspace="dimagi", box="cloud-ec2-9")
    env = cloud_runner.runner_env(u, [u], BOX, uid=2001)
    assert env["PATH"].startswith(f"{u['home']}/.local/bin:")
    assert "CANOPY_SHARED_TOOLS" not in env and env["CANOPY_WEB_REPO_DIR"] == f"{u['home']}/canopy-web"


def test_on_a_runner_takes_the_shared_tools_first_and_roots_clone(cloud_runner):
    [u] = cloud_runner.parse_runners("tree:dimagi", workspace="dimagi", box="cloud-ec2-9")
    env = cloud_runner.runner_env(u, [u], {**BOX, "RUNNER_SHARED_ENV": "1"}, uid=2001)
    tools = f"{cloud_runner.SHARED_ENV_PREFIX}/current/tools"
    assert env["PATH"].split(":")[:2] == [tools, f"{u['home']}/.local/bin"]
    assert env["CANOPY_SHARED_TOOLS"] == tools
    assert env["CANOPY_WEB_REPO_DIR"] == cloud_runner.CANOPY_WEB_REPO_DIR


def test_the_shared_env_is_installed_only_where_turned_on(cloud_runner, monkeypatch, tmp_path):
    ran = []

    def run(argv, **_kw):
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")
    assert cloud_runner.install_shared_env({}, run=run) is False
    assert ran == [["systemctl", "disable", "--now", "canopy-shared-env.timer"]]

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(cloud_runner, "CANOPY_WEB_REPO_DIR", str(repo))
    monkeypatch.setattr(cloud_runner, "SHARED_ENV_DIR", tmp_path / "shared-env")
    monkeypatch.setattr(cloud_runner, "_broker_refs", lambda run: ["abc"])
    shown = {"abc:runner/ec2/shared_env.py": "print('x')\n",
             "abc:runner/canopy_acp/canopy_acp/client.py": 'X = 1\nADAPTER_VERSION = "0.109.1"\n'}
    monkeypatch.setattr(cloud_runner, "_git_root", lambda op, ref, run=None: subprocess.CompletedProcess(
        [], 0 if ref in shown else 128, shown.get(ref, ""), ""))
    ran.clear()
    assert cloud_runner.install_shared_env({"RUNNER_SHARED_ENV": "1"}, run=run) is True
    assert json.loads((tmp_path / "shared-env" / "shared_env.json").read_text()) == {"adapter_version": "0.109.1"}
    assert ran == [["/usr/bin/python3", str(tmp_path / "shared-env" / "shared_env.py"), "--install"]]

    # Stale once the box's code pins something else; never on a guess.
    assert cloud_runner.shared_env_stale() is False
    shown["abc:runner/canopy_acp/canopy_acp/client.py"] = 'ADAPTER_VERSION = "0.119.2"\n'
    assert cloud_runner.shared_env_stale() is True
    cloud_runner.install_shared_env({"RUNNER_SHARED_ENV": "1"}, run=run)
    assert cloud_runner.shared_env_stale() is False
    # A sensitive-data box builds the same tools with no browsers (and the packages those bring).
    box = {"RUNNER_SHARED_ENV": "1", "RUNNER_DATA_MODE": "sensitive_data"}
    assert cloud_runner.shared_env_stale(box) is True
    cloud_runner.install_shared_env(box, run=run)
    assert json.loads((tmp_path / "shared-env" / "shared_env.json").read_text())["browsers"] is False
    assert cloud_runner.shared_env_stale(box) is False
    shown.clear()
    assert cloud_runner.shared_env_stale() is False                           # unreadable: leave it
    (tmp_path / "shared-env" / "shared_env.json").unlink()
    assert cloud_runner.shared_env_stale() is False                           # not installed: not ours to say


def test_a_runner_does_not_fetch_roots_read_only_clone(cloud_runner, monkeypatch, tmp_path):
    repo = tmp_path / "opt-canopy-web"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(cloud_runner, "CANOPY_WEB_REPO_DIR", str(repo))
    checks = {}
    monkeypatch.setattr(cloud_runner, "_set_check", lambda n, s, d="": checks.__setitem__(n, (s, d)))
    monkeypatch.setattr(cloud_runner.os, "access", lambda p, mode: False)
    fetched = []
    monkeypatch.setattr(cloud_runner.subprocess, "run", lambda *a, **k: fetched.append(a))
    assert cloud_runner.ensure_updater_clone() is True
    assert fetched == [] and checks["updater_clone"][0] == "ok"


def test_bootstrap_leaves_claude_to_the_shared_toolchain():
    text = (EC2 / "bootstrap_agents.sh").read_text()
    body = text[text.index("ensure_claude_current() {"):]
    body = body[:body.index("\n}\n")]
    assert body.index("CANOPY_SHARED_TOOLS") < body.index("npm i -g")


@pytest.mark.parametrize("npm, said", [
    ("exit 1", "its versions could not be read from the npm registry"),
    (f"[ \"$1\" = view ] && echo '{_releases({'2.2.0': 72})}' && exit 0; exit 1", "installing 2.2.0 failed"),
    (f"[ \"$1\" = view ] && echo '{_releases({'2.1.0': 72})}' && exit 0; exit 1", ""),
    # Installed, but the `claude` that runs is not it: the start check fails and the old one goes back.
    (f"[ \"$1\" = view ] && echo '{_releases({'2.2.0': 72})}'; exit 0", "2.2.0 did not pass its start check"),
])
def test_a_claude_code_the_bootstrap_could_not_update_is_a_warning_on_the_runner(cloud_runner, monkeypatch,
                                                                                tmp_path, npm, said):
    """It was a line in the box's log and a green bootstrap, for two months."""
    text = (EC2 / "bootstrap_agents.sh").read_text()
    body = text[text.index("claude_not_updated() {"):]
    body = body[:body.index("\n}\n", body.index("ensure_claude_current() {")) + 3]
    bins = tmp_path / "bin"
    bins.mkdir()
    for name, script in (("npm", npm), ("claude", "echo '2.1.0 (Claude Code)'")):
        (bins / name).write_text(f"#!/bin/sh\n{script}\n")
        (bins / name).chmod(0o755)
    mark = tmp_path / "mark"
    mark.write_text("left from the last start")
    stubs = "ok() { :; }; warn() { :; }; hold_claims() { :; }; release_claims() { :; }\n"
    subprocess.run(["bash", "-euc", f"SCRIPT_DIR={EC2}\n{stubs}{body}\nensure_claude_current"], check=True,
                   env={"PATH": f"{bins}:/usr/bin:/bin", "HOME": str(tmp_path), "CANOPY_CLAUDE_UPDATE_FILE": str(mark)})
    assert mark.read_text() == said
    checks = {}
    monkeypatch.setattr(cloud_runner, "_set_check", lambda n, s, d="": checks.__setitem__(n, (s, d)))
    monkeypatch.setattr(cloud_runner, "CLAUDE_UPDATE_FILE", mark)
    monkeypatch.setattr(cloud_runner, "_version_of", lambda cmd: "2.1.0")
    for name in ("_box_feature_checks", "_plugins_check", "_canopy_cli_check"):
        monkeypatch.setattr(cloud_runner, name, lambda: None)
    cloud_runner._slow_checks()
    assert checks["claude.version"] == (("warn", f"Claude Code 2.1.0: not updated, {said}") if said
                                        else ("ok", "Claude Code 2.1.0"))


# ── turn users ───────────────────────────────────────────────────────────────

def _published(se, tmp_path) -> pathlib.Path:
    _build(se, tmp_path, World(se))
    return tmp_path / "shared"


def test_a_turn_user_gets_the_shared_tools_and_its_own_home(se, tb, tmp_path, monkeypatch):
    prefix = _published(se, tmp_path)
    monkeypatch.setattr(turn_farm, "shared_env_module", lambda: se)
    runner_home = pathlib.Path("/home/cu-dimagi")
    env, argv = tb.shared_overlay({"PATH": "/home/cu-dimagi/.local/bin:/usr/bin", "HOME": "/home/cu-dimagi"},
                                  ["/home/cu-dimagi/.local/bin/claude", "-p"], runner_home,
                                  pathlib.Path("/var/lib/canopy-turns/dimagi/home/ada"), prefix)
    shared_bin = str(se.current_gen(prefix) / "bin")
    # PATH follows a rebuild (a turn that began with an old canopy CLI gets the new one); the command
    # itself is named in its generation, which is how a rebuild knows a turn still runs from it.
    assert env["PATH"] == f"{prefix}/current/bin:/usr/bin" and env["HOME"] == "/var/lib/canopy-turns/dimagi/home/ada"
    assert argv == [f"{shared_bin}/claude", "-p"]
    assert tb.shared_overlay({}, [f"{prefix}/current/tools/claude"], runner_home, pathlib.Path("/h"),
                             prefix)[1] == [f"{shared_bin}/claude"]
    # A command that is not the runner's, or has no shared copy, is left alone.
    assert tb.shared_overlay({}, ["/usr/bin/git"], runner_home, pathlib.Path("/h"), prefix)[1] == ["/usr/bin/git"]
    assert tb.shared_overlay({}, ["/home/cu-dimagi/x"], runner_home, pathlib.Path("/h"), prefix)[1] == \
        ["/home/cu-dimagi/x"]


def test_a_turn_user_finds_canopy_repo_worktree_and_gets_its_own_checkout(se, tb, tmp_path, monkeypatch):
    """The command agents' procedures name, run as a turn user has it: found on its PATH, made in its own
    home. The repo's default branch is not `main`, and its origin is reached by the turn's own git settings."""
    monkeypatch.setattr(turn_farm, "shared_env_module", lambda: se)
    assert se.RUNNER_PROGRAM == turn_names.RELAY           # what a turn user already runs
    monkeypatch.setattr(se, "RUNNER_PROGRAM", str(EC2 / "cloud_runner.py"))
    prefix = _published(se, tmp_path)

    def git(*args, cwd):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(text):
        (origin / "README.md").write_text(text)
        git("add", "-A", cwd=origin)
        git("commit", "-qm", text, cwd=origin)

    origin = tmp_path / "github" / "acme" / "tools.git"
    origin.mkdir(parents=True)
    git("init", "-q", "-b", "trunk", cwd=origin)
    commit("v1")
    home, theirs = tmp_path / "home", "/home/cu-dimagi"
    home.mkdir()
    env, _ = tb.shared_overlay(
        {"PATH": f"{theirs}/.local/bin:/usr/bin:/bin", "WORK_DIR": str(home / "work"), "CANOPY_REPO_OWNER": "acme",
         "CANOPY_REPO_WORKTREE_KEY": "sess-1", "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_VALUE_0": "https://github.com/",
         "GIT_CONFIG_KEY_0": f"url.{tmp_path}/github/.insteadOf"}, ["claude"], pathlib.Path(theirs), home, prefix)

    def ask(*args, **more):
        return subprocess.run(["sh", "-c", 'canopy-repo-worktree "$@"', "sh", *args], env={**env, **more}, cwd=home,
                              capture_output=True, text=True)

    first = ask("tools")
    assert first.returncode == 0, first.stderr
    path = home / "work" / "repos" / "acme.tools" / "sess-1"
    assert first.stdout == f"{path}\n"
    assert git("status", "--porcelain", cwd=path) == "" and (path / "README.md").read_text() == "v1"
    assert path.stat().st_uid == os.getuid() and os.access(path, os.W_OK)
    commit("v2")
    assert ask("tools").stdout == first.stdout and (path / "README.md").read_text() == "v2"
    assert (pathlib.Path(ask("tools", CANOPY_REPO_WORKTREE_KEY="sess-2").stdout.strip()) / "README.md").read_text() == "v2"

    # A repo this turn's login cannot read is refused, though an earlier turn of the agent's cloned it.
    origin.rename(origin.with_name("private"))
    for args, more in ((["tools"], {"CANOPY_REPO_WORKTREE_KEY": "sess-3"}), (["nowhere"], {}), (["../x"], {}), ([], {}),
                       (["tools"], {"CANOPY_REPO_WORKTREE_KEY": ""})):
        refused = ask(*args, **more)
        assert refused.returncode != 0 and refused.stdout == "" and refused.stderr.strip(), args
    assert not path.with_name("sess-3").exists()


def test_a_box_whose_tools_are_otherwise_current_builds_to_get_a_changed_command(se, tmp_path, monkeypatch):
    world = World(se)
    _build(se, tmp_path, world)
    monkeypatch.setattr(se, "RUNNER_PROGRAM", "/elsewhere.py")
    assert _build(se, tmp_path, world)["built"]
    assert "/elsewhere.py" in (se.current_gen(tmp_path / "shared") / "bin" / "canopy-repo-worktree").read_text()


def test_a_runners_newer_canopy_plugin_rebuilds_the_shared_toolchain(tmp_path, monkeypatch):
    """An older CLI refuses to send email, so an hourly rebuild left turn users mute after a release."""
    monkeypatch.setattr(turn_upkeep, "_CANOPY_STEP", {"at": 0.0})
    prefix, home, asked = tmp_path / "shared", tmp_path / "home", []
    clone = home / ".claude/plugins/marketplaces/canopy/pyproject.toml"
    clone.parent.mkdir(parents=True)
    clone.write_text('[project]\nname = "canopy"\nversion = "0.2.1067"\n')

    def ask(now):
        return turn_upkeep.keep_canopy_in_step(lambda: {1: {"id": "dimagi", "home": str(home)}}, now=now, prefix=prefix,
                                      run=lambda argv, **k: asked.append(argv))
    assert ask(1000) is False                                     # no shared toolchain here
    lib = prefix / "current/uv-tools/canopy/lib/python3.13/site-packages"
    (lib / "canopy-0.2.1066.dist-info").mkdir(parents=True)
    assert ask(1000) is True and asked == [["systemctl", "start", "--no-block", "canopy-shared-env.service"]]
    assert ask(1060) is False and ask(1000 + turn_upkeep.CANOPY_STEP_EVERY) is True     # still behind: not every minute
    (lib / "canopy-0.2.1066.dist-info").rename(lib / "canopy-0.2.1067.dist-info")
    assert ask(9000) is False                                     # in step
    clone.write_text('version = "not a version"')
    assert ask(9000) is False
    clone.unlink()
    clone.symlink_to("/etc/passwd")                               # the runner's to write: never followed
    assert ask(9000) is False


def test_without_a_published_toolchain_only_home_changes(se, tb, tmp_path, monkeypatch):
    monkeypatch.setattr(turn_farm, "shared_env_module", lambda: se)
    env, argv = tb.shared_overlay({"PATH": "/a"}, ["claude"], pathlib.Path("/home/r"), pathlib.Path("/h"),
                                  tmp_path / "none")
    assert env == {"PATH": "/a", "HOME": "/h"} and argv == ["claude"]


def _runner_home(tmp_path) -> pathlib.Path:
    home = tmp_path / "home" / "cu-dimagi"
    plugin = home / ".claude/plugins/cache/ace/ace/1.0"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text("{}")
    deps = home / ".claude/plugins/data/ace-ace/node-deps/h/node_modules"
    deps.mkdir(parents=True)
    (deps / "x.js").write_text("1")
    deps.parent.chmod(0o700)      # as its installer (mktemp) leaves it
    (plugin / "node_modules").symlink_to(deps)
    (home / ".claude/plugins/data/ace-ace/state.json").write_text("a plugin's own state")
    (home / ".claude/plugins/installed_plugins.json").write_text("{}")
    return home


def _cp_as_runner(calls):
    def run(argv, **kw):
        calls.append((list(argv), kw.get("user")))
        return subprocess.run(argv, capture_output=True, text=True)   # as this test's user
    return run


def test_a_turn_user_sees_the_runners_plugins_through_a_farm_root_owns(tb, tmp_path):
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    calls = []
    binds = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner(calls))
    dests = [d for _s, d in binds]
    assert dests == [str(home / ".claude/plugins/cache"), str(home / ".claude/plugins/data/ace-ace/node-deps"),
                     str(home / ".claude/plugins/installed_plugins.json")]
    # Never a path in the runner's home as a mount's SOURCE: a farm under root's folder.
    share = tmp_path / "turns" / "dimagi" / "share"
    for src, _d in binds:
        assert pathlib.Path(src).is_relative_to(share)
    # Hard links (no bytes copied), made as the runner, so it reads nothing the runner can't.
    src = pathlib.Path(binds[0][0]) / "ace/ace/1.0/plugin.json"
    assert src.stat().st_ino == (home / ".claude/plugins/cache/ace/ace/1.0/plugin.json").stat().st_ino
    assert all(user == os.getuid() and (argv[:2] == ["cp", "-al"] or argv[0] == "find") for argv, user in calls)
    # A folder its installer left 0700 is open to the turn, and the runner's own is as it was.
    assert (pathlib.Path(binds[1][0]) / "h").stat().st_mode & 0o777 == 0o755
    assert (home / ".claude/plugins/data/ace-ace/node-deps/h").stat().st_mode & 0o777 == 0o700
    # A plugin's own state is not shared, only its built deps.
    assert not any("state.json" in str(p) for p in share.rglob("*"))
    # Unchanged plugins: the same farm, no copying, marked used; and the turn does not wait for
    # old farms to be deleted (37 s, live: past the runner's wait, so it ran as the runner).
    calls.clear()
    farm = next(p for p in share.iterdir() if not p.name.startswith("."))
    olds = [share / f"old{i}" for i in range(4)]
    for d in (farm, *olds):
        d.mkdir(exist_ok=True)
        os.utime(d, (1, 1))
    assert tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner(calls)) == binds
    assert calls == []
    assert farm.stat().st_mtime > 1 and all(d.is_dir() for d in olds)


def test_a_turn_gets_the_plugins_installed_just_before_it(tb, tmp_path):
    """Its own claim installs an agent's or canopy's newest release: a turn started to try it must have it."""
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    first = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))
    newer = home / ".claude/plugins/cache/ace/ace/2.0"
    newer.mkdir()
    (newer / "plugin.json").write_text("{}")
    os.utime(home / ".claude/plugins/installed_plugins.json", ns=(1, 1))
    binds = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))
    assert binds != first and (pathlib.Path(binds[0][0]) / "ace/ace/2.0/plugin.json").exists()


def test_a_plugin_installed_while_the_farm_is_made_is_in_it(tb, tmp_path):
    """The cache is copied before the list of what is installed: an install between the two gave a turn a
    list naming a version its copy lacked, so it ran without canopy's rails and with no error."""
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    listed = home / ".claude/plugins/installed_plugins.json"
    copy, installs = _cp_as_runner([]), ["2.0"]

    def run(argv, **kw):
        if argv[0] == "cp" and str(listed) in argv and installs:
            new = home / ".claude/plugins/cache/canopy/canopy" / installs.pop()
            new.mkdir(parents=True)
            (new / "plugin.json").write_text("{}")
            listed.write_text(json.dumps({"version": 2, "plugins": {"canopy@canopy": [{"installPath": str(new)}]}}))
        return copy(argv, **kw)
    binds = dict((d, s) for s, d in tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=run))
    assert not installs
    assert (pathlib.Path(binds[str(home / ".claude/plugins/cache")]) / "canopy/canopy/2.0/plugin.json").exists()


def test_changed_plugins_start_on_the_last_farm_when_the_new_one_is_slow(tb, tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[tb.plugin_share.__module__], "FARM_FRESH_SECONDS", 0.1)
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    first = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))
    newer = home / ".claude/plugins/cache/ace/ace/2.0"
    newer.mkdir()
    (newer / "plugin.json").write_text("{}")
    (home / ".claude/plugins/installed_plugins.json").write_text('{"v": 2}')
    os.utime(home / ".claude/plugins/installed_plugins.json", ns=(1, 1))
    gate = __import__("threading").Event()

    def slow(argv, **kw):
        gate.wait(10)
        return subprocess.run(argv, capture_output=True, text=True)
    assert tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=slow) == first   # not waited for any longer
    gate.set()
    for t in __import__("threading").enumerate():
        if t.name == "farm-dimagi":
            t.join(10)
    latest = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))
    assert latest != first and (pathlib.Path(latest[0][0]) / "ace/ace/2.0/plugin.json").exists()


def test_a_symlinked_share_is_not_followed(tb, tmp_path):
    home = _runner_home(tmp_path)
    elsewhere = tmp_path / "another-home-cache"
    elsewhere.mkdir()
    cache = home / ".claude/plugins/cache"
    cache.rename(tmp_path / "moved")
    cache.symlink_to(elsewhere)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    with pytest.raises(tb.Refused, match="no plugins installed yet"):
        tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))


def test_a_turn_with_no_plugins_to_give_does_not_start(tb, tmp_path):
    """canopy's gating guard is one of them: a turn without them ran with no rails, and no error."""
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}

    def run(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "cp: denied")
    with pytest.raises(tb.Refused, match="canopy's rails"):
        tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=run)

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 300)
    with pytest.raises(tb.Refused, match="canopy's rails"):
        tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=slow)
    (tmp_path / "fresh").mkdir()
    with pytest.raises(tb.Refused, match="no plugins installed yet"):
        tb.plugin_share(tmp_path / "turns", "dimagi", {**runner, "home": str(tmp_path / "fresh")}, run=run)
    with pytest.raises(tb.Refused):
        tb.plugin_share(tmp_path / "turns", "dimagi", {"id": "dimagi"}, run=run)


def test_a_turn_waits_for_the_farm_another_is_making(tb, tmp_path):
    import threading  # noqa: PLC0415
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    making, go, copy = threading.Event(), threading.Event(), _cp_as_runner([])

    def slow(argv, **kw):
        making.set()
        go.wait(20)
        return copy(argv, **kw)
    got: list = []
    first = threading.Thread(target=lambda: got.append(
        tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=slow)))
    first.start()
    assert making.wait(20)
    second = threading.Thread(target=lambda: got.append(
        tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=copy)))
    second.start()
    go.set()
    first.join(20)
    second.join(20)
    assert len(got) == 2 and got[0] == got[1] and got[0]


def test_the_relay_unit_mounts_the_farm_read_only(tb):
    argv = tb.relay_argv("u", "ct-dimagi-ada", pathlib.Path("/h"), pathlib.Path("/a"),
                         [("/var/lib/canopy-turns/dimagi/share/k/0", "/home/cu-dimagi/.claude/plugins/cache")])
    props = [a.split("=", 1)[1] for a in argv if a.startswith("--property=")]
    assert ("BindReadOnlyPaths=-/var/lib/canopy-turns/dimagi/share/k/0:/home/cu-dimagi/.claude/plugins/cache"
            in props)
    assert "ProtectHome=tmpfs" in props
    assert not any(p.startswith("BindReadOnlyPaths") for p in
                   [a for a in tb.relay_argv("u", "x", pathlib.Path("/h"), pathlib.Path("/a")) if "property" in a])


def test_the_turn_broker_ships_with_the_shared_env_reader(cloud_runner, monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(cloud_runner, "CANOPY_WEB_REPO_DIR", str(repo))
    monkeypatch.setattr(cloud_runner, "TURN_BROKER_DIR", tmp_path / "tb")
    monkeypatch.setattr(cloud_runner, "_broker_refs", lambda run: ["abc"])
    monkeypatch.setattr(cloud_runner, "_git_root", lambda op, ref, run=None: subprocess.CompletedProcess(
        [], 0, f"# {ref}\n", ""))
    run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")  # noqa: E731
    assert cloud_runner.install_turn_broker({"RUNNER_TURN_USERS": "1"}, run=run) is True
    assert (tmp_path / "tb" / "shared_env.py").read_text() == "# abc:runner/ec2/shared_env.py\n"
    assert (tmp_path / "tb" / "prune_caches.py").read_text() == "# abc:runner/ec2/prune_caches.py\n"


def test_a_claude_code_hold_is_installed_instead_of_the_latest(se):
    """versions.json `claude_code.hold` (passed in shared_env.json) is the fleet-wide rollback of a bad release."""
    calls = []

    def run(argv, **_kw):
        calls.append(argv)
        out = ("deadbeef" * 5 + "\tHEAD\n" if argv[:2] == ["git", "ls-remote"]
               else _releases({"9.9.9": 72}) if se.CLAUDE_PACKAGE in argv else "9.9.9\n")
        return subprocess.CompletedProcess(argv, 0, out, "")

    http = lambda _url: json.dumps({"tag_name": "v1.0.0"})  # noqa: E731
    held = se.resolve_versions({"adapter_version": "0.109.1", "claude_code_hold": "2.1.353"}, run=run, http=http)
    assert held["claude_code"] == "2.1.353"
    assert not any(se.CLAUDE_PACKAGE in a for a in calls)
    latest = se.resolve_versions({"adapter_version": "0.109.1"}, run=run, http=http)
    assert latest["claude_code"] == "9.9.9"


@pytest.mark.parametrize("releases, conf, have, want", [
    ({"2.1.1": 90, "2.1.2": 49, "2.1.3": 47}, {}, "", "2.1.2"),                  # 48 hours after it came out
    ({"2.1.9": 90, "2.1.10": 60}, {}, "", "2.1.10"),                             # by number, not by text
    ({"2.1.1": 90, "2.1.2": 20, "2.1.3": 5}, {}, "2.1.2", "2.1.2"),              # never back to an older one
    ({"2.1.1": 90, "2.1.2": 20}, {"claude_code_min": "2.1.2"}, "2.1.1", "2.1.2"),  # the minimum does not wait
    ({"2.1.1": 5}, {"claude_code_hold": "2.0.7"}, "2.1.1", "2.0.7"),             # a hold is a hold
    ({"2.2.0-beta.1": 80, "2.1.1": 90}, {}, "", "2.1.1"),
])
def test_a_claude_code_release_is_taken_48_hours_after_it_came_out(se, releases, conf, have, want):
    run = lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, _releases(releases), "")  # noqa: E731
    assert se.choose_claude(conf, have, run=run) == want


def test_a_withdrawn_claude_code_release_is_left(se):
    """Taken down from npm, or `latest` moved back past it: not chosen, and not kept."""
    def choose(have, **kw):
        out = _releases({"2.1.1": 90, "2.1.2": 60}, **kw)
        return se.choose_claude({}, have, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, out, ""))
    assert choose("2.1.2", gone=("2.1.2",)) == "2.1.1"
    assert choose("2.1.2", latest="2.1.1") == "2.1.1"


@pytest.mark.parametrize("out", ["", "not json", "[]", '{"versions": ["2.1.1"]}', _releases({"2.1.1": 3})])
def test_no_claude_code_to_choose_is_an_error_not_a_guess(se, out):
    with pytest.raises(se.BuildError):
        se.choose_claude({}, run=lambda argv, **_kw: subprocess.CompletedProcess(argv, 0, out, ""))


_ADAPTER = """#!/usr/bin/env python3
import json, os, subprocess, sys
for line in sys.stdin:
    m = json.loads(line)
    ok = m["method"] == "initialize" or subprocess.run([os.environ["CLAUDE_CODE_EXECUTABLE"], "session"]).returncode == 0
    print("a log line")
    print(json.dumps({"id": m["id"], **({"result": {"sessionId": "s"}} if ok else {"error": {"message": "exited 1"}})}),
          flush=True)
"""


@pytest.mark.parametrize("claude, adapter, said", [
    ("echo '2.1.2 (Claude Code)'", _ADAPTER, ""),
    ("echo '2.1.2 (Claude Code)'", None, ""),
    ("echo '2.1.1 (Claude Code)'", _ADAPTER, "`claude --version` said '2.1.1 (Claude Code)'"),
    ("exit 1", _ADAPTER, "`claude --version` said ''"),
    ("[ \"$1\" = --version ] && echo 2.1.2 && exit 0; exit 1", _ADAPTER, "session/new failed"),
    ("echo 2.1.2", "#!/bin/sh\nexit 0\n", "the ACP adapter stopped"),
])
def test_a_claude_code_that_cannot_open_a_session_fails_its_start_check(se, tmp_path, claude, adapter, said):
    for name, text in (("claude", f"#!/bin/sh\n{claude}\n"), ("claude-agent-acp", adapter)):
        if text:
            (tmp_path / name).write_text(text)
            (tmp_path / name).chmod(0o755)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    if not said:
        return se.check_starts(tmp_path, "2.1.2", env)
    with pytest.raises(se.BuildError) as exc:
        se.check_starts(tmp_path, "2.1.2", env)
    assert said in str(exc.value) or ("Broken pipe" in str(exc.value) and "stopped" in said)


def test_a_claude_code_that_fails_its_start_check_is_never_published(se, tmp_path):
    world = World(se)
    first = _build(se, tmp_path, world)
    world.fail = "session/new"       # the start check's own program
    status = _build(se, tmp_path, world, force=True)
    assert not status["ok"] and "did not pass its start check" in status["errors"][0]
    assert status["current"] is None or status["current"] == first["built"]
    assert se.current_gen(tmp_path / "shared").name == first["built"]


def test_a_turn_user_sees_every_plugin_marketplace_but_no_other_agents_clone(tb, tmp_path):
    """Claude Code loads none of a marketplace's plugins when the marketplace's folder is missing,
    and an agent's plugin from that folder alone: a manifest with no plugin beside it loaded as one
    with no skills. A turn user sees no other agent's clone and no agent-deps, so a marketplace
    living there gets a copy of its manifest and its INSTALLED plugins; a git marketplace (canopy's
    clone) is shared as it is. The runner's own known_marketplaces.json is never written through its hard link."""
    home = _runner_home(tmp_path)
    git_mkt = home / ".claude/plugins/marketplaces/canopy/.claude-plugin"
    git_mkt.mkdir(parents=True)
    (git_mkt / "marketplace.json").write_text('{"name": "canopy"}')
    for clone in ("agents/ace", "agents/ada", ".claude/plugins/agent-deps/nova"):
        (home / clone / ".claude-plugin").mkdir(parents=True)
        name = clone.rsplit("/", 1)[-1]
        (home / clone / ".claude-plugin/marketplace.json").write_text(json.dumps(
            {"name": name, "metadata": {"pluginRoot": "./x"},
             "plugins": [{"name": name, "source": "./"}, {"name": "not-installed", "source": "./y"}]}))
        (home / clone / "SECRET-ish.md").write_text("an agent's own work")
    known = {
        "canopy": {"source": {"source": "git", "url": "https://example/canopy.git"},
                   "installLocation": str(home / ".claude/plugins/marketplaces/canopy")},
        "ace": {"source": {"source": "directory", "path": str(home / "agents/ace")},
                "installLocation": str(home / "agents/ace")},
        "ada": {"source": {"source": "directory", "path": str(home / "agents/ada")},
                "installLocation": str(home / "agents/ada")},
        "nova": {"source": {"source": "directory", "path": str(home / ".claude/plugins/agent-deps/nova")},
                 "installLocation": str(home / ".claude/plugins/agent-deps/nova")},
        "gone": {"source": {"source": "directory", "path": str(home / "agents/gone")},
                 "installLocation": str(home / "agents/gone")},
    }
    (home / ".claude/plugins/installed_plugins.json").write_text(json.dumps({"version": 2, "plugins": {
        "ace@ace": [{"installPath": str(home / ".claude/plugins/cache/ace/ace/1.0")}],
        "ada@ada": [{"installPath": str(home / "agents/ada")}]}}))      # not in the cache: not copied
    runner_known = home / ".claude/plugins/known_marketplaces.json"
    runner_known.write_text(json.dumps(known))
    before = runner_known.read_text()
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    calls = []
    binds = dict((d, s) for s, d in tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner(calls)))
    assert runner_known.read_text() == before                      # the runner's file is untouched
    seen = json.loads(pathlib.Path(binds[str(runner_known)]).read_text())
    manifests = home / turn_farm.MANIFESTS_REL
    assert seen["canopy"]["installLocation"] == str(home / ".claude/plugins/marketplaces/canopy")
    for name in ("ace", "ada", "nova"):
        assert seen[name]["installLocation"] == seen[name]["source"]["path"] == str(manifests / name)
    assert seen["gone"] == known["gone"]                            # unreadable: left as it was
    # Mounted where the turn looks: the canopy clone whole, the others with what is installed.
    assert str(home / ".claude/plugins/marketplaces") in binds
    farm_manifests = pathlib.Path(binds[str(manifests)])
    assert sorted(p.relative_to(farm_manifests).as_posix() for p in farm_manifests.rglob("*") if p.is_file()) == [
        "ace/.claude-plugin/marketplace.json", "ace/plugins/ace/plugin.json",
        "ada/.claude-plugin/marketplace.json", "nova/.claude-plugin/marketplace.json"]
    ace = json.loads((farm_manifests / "ace/.claude-plugin/marketplace.json").read_text())
    assert [p["source"] for p in ace["plugins"]] == ["./plugins/ace", "./y"] and "pluginRoot" not in ace["metadata"]
    assert not any("SECRET-ish" in str(p) for p in (tmp_path / "turns").rglob("*"))
    # Read as the runner, never as root.
    assert all(user == os.getuid() for _argv, user in calls)


def test_a_farm_made_by_other_code_is_not_served_while_the_new_one_is_made(tb, tmp_path):
    """The last farm is served while a changed one is made, but only one that shares what this code
    shares: a farm from before marketplaces were shared would leave a turn with no canopy plugin."""
    home = _runner_home(tmp_path)
    runner = {"id": "dimagi", "user": "cu-dimagi", "home": str(home), "uid": os.getuid(), "gid": os.getgid()}
    old = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))
    (home / ".claude/plugins/marketplaces/canopy/.claude-plugin").mkdir(parents=True)   # newly shared
    binds = tb.plugin_share(tmp_path / "turns", "dimagi", runner, run=_cp_as_runner([]))
    assert binds != old and str(home / ".claude/plugins/marketplaces") in [d for _s, d in binds]
