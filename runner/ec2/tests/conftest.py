"""Loads runner/ec2/cloud_runner.py by path.

cloud_runner.py is deliberately stdlib-only and lives under a hyphenated
directory (`ec2-runner`), which is not a valid Python package name — it can
never be `import`ed as `deploy.ec2_runner.cloud_runner`. Loading it via
importlib.util by its file path sidesteps that entirely and needs no
packaging changes to the runner itself.
"""
from __future__ import annotations

import atexit
import importlib.util
import os
import pathlib
import shutil
import socketserver
import sys
import tempfile

import pytest

# A fake server's shutdown() waits for serve_forever to look at its flag, by default every half second.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)

_MODULE_PATH = pathlib.Path(__file__).resolve().parent.parent / "cloud_runner.py"
# A root daemon imports its parts as the files beside it (broker_base.py, turn_names.py, …).
sys.path.insert(0, str(_MODULE_PATH.parent))

# The runner shells out to `canopy` for an agent's secrets. On a machine with the CLI
# and a device key (a laptop; CI has neither), every test that drove a turn made a REAL
# read of a real agent's vault: 30 of hal's per full run, plus trellis and scout, which
# reached hundreds of reads and owner alerts. So the name
# `canopy` resolves to a stand-in that refuses, from before any test or collection runs,
# in every xdist worker. A test wanting CLI behaviour fakes subprocess.run, as they do.
_STANDIN_DIR = tempfile.mkdtemp(prefix="no-real-canopy-")
atexit.register(shutil.rmtree, _STANDIN_DIR, ignore_errors=True)

# An agent's turn on a runner box runs as the runner's user with the runner's own
# environment (`runner_env`: CANOPY_RUNNER_INSTANCE, IN_FLIGHT_FILE, STATE_FILE,
# RUNNER_TOKEN_FILE, CANOPY_RUNNER_SUPERVISED …). A turn that runs this suite there
# would load cloud_runner with the LIVE runner's paths: tests then rewrite its in-flight
# marker and runner token and delete every running turn's relay state under
# `<home>/.canopy-runner/turns`, which cuts off every turn on the box at once. So the
# runner's identity is dropped and every box path points into a throwaway directory,
# before any test or collection loads the module, in every xdist worker. A test that
# needs one of these sets it itself (monkeypatch + `load_cloud_runner`).
LIVE_RUNNER_ENV = (
    "CANOPY_RUNNER_INSTANCE", "CANOPY_RUNNER_SUPERVISED", "CANOPY_SERVES_KIND", "CANOPY_SERVES_AGENT",
    # The real canopy-web: a test that forgot to fake a call reached production from every agent's turn.
    "CANOPY_BASE_URL", "CANOPY_WEB_API_URL", "JOURNAL_STREAM",
    "RUNNER_NAME", "RUNNER_HOST", "RUNNER_WORKSPACE", "RUNNER_AGENTS", "AGENT_SLUGS", "RUNNER_PROJECTS",
    "RUNNER_SESSIONS", "RUNNER_EXECUTOR", "RUNNER_DATA_MODE", "RUNNER_EGRESS", "CANOPY_EGRESS_PORT",
    "WORK_DIR", "AGENT_ROOT", "RUNNER_TOKEN_FILE", "IN_FLIGHT_FILE", "RUNNER_SRC_DIR",
    "CANOPY_WEB_REPO_DIR", "CANOPY_BASE_URL_OVERRIDE_FILE", "CANOPY_DEVICE_KEY_KIND", "CANOPY_ECDH_BROKER",
    "CANOPY_GOG_SECRET_FILE", "CANOPY_TURN_ENV_ROOT", "TURN_STATE_ROOT", "SUPERVISOR_FILE",
    "UPDATE_DECISION_FILE", "BUILD_INFO_FILE", "DISK_USAGE_DIR", "CANOPY_RUNNER_ETC",
)
_BOX_DIR = tempfile.mkdtemp(prefix="no-live-runner-")
atexit.register(shutil.rmtree, _BOX_DIR, ignore_errors=True)
for _name in LIVE_RUNNER_ENV + ("RUNNER_TURN_USERS", "RUNNER_SHARED_ENV"):
    os.environ.pop(_name, None)
# What the runner tells one turn about itself. A test that builds a turn's environment starts
# from this process's, so inside an agent's turn it would find that turn's values in it.
LIVE_TURN_ENV = ("CANOPY_AGENT_ENV_FILE",)
for _name in LIVE_TURN_ENV:
    os.environ.pop(_name, None)
# A turn's shell also carries its agent's real credentials, and a failing assertion about an
# environment prints that environment into the turn's transcript. So no test sees one.
SECRET_ENV_SUFFIXES = ("TOKEN", "SECRET", "PASSWORD", "_KEY", "_PAT")
for _name in list(os.environ):
    if _name.upper().endswith(SECRET_ENV_SUFFIXES) or _name.startswith("GIT_CONFIG_"):
        os.environ.pop(_name)
os.environ["RUNNER_HOME"] = os.path.join(_BOX_DIR, "runner-home")
os.environ["CANOPY_TURNS_ROOT"] = os.path.join(_BOX_DIR, "turn-users")
os.environ["STATE_FILE"] = os.path.join(_BOX_DIR, "home", ".canopy-cloud-runner.json")
# The runner keeps its own files under `~/.canopy` and `~/.canopy-runner`. An agent's real home holds
# that agent's, which a test may neither meet nor change, and may not be able to.
os.environ["HOME"] = os.path.join(_BOX_DIR, "home")
os.makedirs(os.environ["HOME"], mode=0o700)
CANOPY_STANDIN = os.path.join(_STANDIN_DIR, "canopy")
with open(CANOPY_STANDIN, "w") as _fh:
    _fh.write('#!/bin/sh\necho "the real canopy CLI is not reachable from the runner tests" >&2\nexit 1\n')
os.chmod(CANOPY_STANDIN, 0o755)
# Agents run this suite on the runner box itself, beside live turns, as a user whose
# sudoers line lets the runner restart its own unit and start its updater. A test that
# reached the real `sudo` or `systemctl` there would restart canopy-runner and cut
# every turn in flight. Both names resolve to refusing stand-ins, like `canopy`; a test
# wanting their behaviour fakes subprocess.run.
HOST_STANDINS = {}
for _name in ("sudo", "systemctl"):
    HOST_STANDINS[_name] = os.path.join(_STANDIN_DIR, _name)
    with open(HOST_STANDINS[_name], "w") as _fh:
        _fh.write(f'#!/bin/sh\necho "the runner tests may not run the real {_name}" >&2\nexit 1\n')
    os.chmod(HOST_STANDINS[_name], 0o755)
os.environ["PATH"] = f"{_STANDIN_DIR}{os.pathsep}{os.environ.get('PATH', '')}"


def _load_cloud_runner():
    spec = importlib.util.spec_from_file_location("cloud_runner", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["cloud_runner"] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    # A turn for an agent with no clone bootstraps the box first; in a test that
    # would clone real private repos. Tests that exercise it set their own.
    module._LAZY_BOOTSTRAPPER = lambda slug, env=None: None
    module._LAZY_CLONER = lambda slug, env: None
    # A claim installs the agent's pulled clone with the canopy plugin in the developer's
    # real home; tests of that set their own updater.
    module._canopy_fleet_updater = lambda *_: None
    # Also when a test replaces PATH: `_canopy_cli` falls back to ~/.local/bin.
    module._canopy_cli = lambda: CANOPY_STANDIN
    # A finish a fake `_api` refused is kept on disk for a retry: never in the
    # developer's real home, and never carried from one test into the next.
    module.PENDING_FINISH_FILE = pathlib.Path(tempfile.mkdtemp(prefix="pending-finish-")) / "p.json"
    return module


@pytest.fixture
def load_cloud_runner():
    """A callable, so a test can set env vars (via monkeypatch) BEFORE the
    module-level RUNNER_CAPS/RUNNER_SESSIONS/etc. reads happen at import time."""
    return _load_cloud_runner


@pytest.fixture
def cloud_runner(load_cloud_runner):
    """A freshly (re)loaded module per test with whatever env is ambient at
    fixture-setup time — cheap, and guarantees no test can leak module-level
    state (RUNNER_CAPS, _stop, ...) into another. Tests that care about
    specific env values should use `load_cloud_runner` directly instead, so
    they can set env before loading."""
    return load_cloud_runner()


@pytest.fixture(autouse=True)
def _no_aws_device_proof(monkeypatch):
    """Every resolve tries to attach the box's IAM-role device proof (Canopy Vault Phase 1b),
    which reads IMDS — through urllib.request.urlopen, which many tests fake to record
    what the runner fetched. Off by default here; tests/test_aws_device_proof.py turns it
    back on and points IMDS at a closed port."""
    monkeypatch.setenv("CANOPY_DEVICE_KEY", "0")


@pytest.fixture(autouse=True)
def _legacy_secret_files_by_default(monkeypatch):
    """Off-disk turn envs (docs/architecture/runners.md § Several runners on one machine) turn on when the
    installed canopy CLI is new enough — which `subprocess.run` fakes in many tests
    cannot answer honestly. The tests written before it pin the legacy file path, so
    it stays the default here; tests/test_turn_env_off_disk.py turns it back on."""
    monkeypatch.setenv("RUNNER_SECRET_FILES", "1")
    for name in ("CANOPY_RUNNER_INSTANCE", "CANOPY_GOG_SECRET_FILE", "CANOPY_TURN_ENV_ROOT", "CANOPY_ON_USE_FILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_memory_pressure_of_the_test_box(monkeypatch):
    """The claim gate reads this machine's own memory pressure, which a busy one has. Out of
    reach by default here; tests/test_claim_gate.py sets it and fakes the reading."""
    monkeypatch.setenv("CLAIM_MAX_MEMORY_WAIT_PCT", "1000")


@pytest.fixture(autouse=True)
def _no_credential_probe(monkeypatch):
    """Staging a credential probes it with a real `claude -p` (one short turn).
    Off by default here, so no test spends usage or waits on a CLI;
    tests/test_credential_probe.py turns it back on with subprocess faked."""
    monkeypatch.setenv("CLAUDE_PROBE", "0")


@pytest.fixture(autouse=True)
def _no_disk_sweep(monkeypatch):
    """The heartbeat starts a disk sweep (maybe_sweep_disk), which deletes old
    entries in the real /tmp. Off by default here, so no test that drives a beat
    can touch the machine it runs on; tests/test_scratch_sweep.py turns it on with
    its roots pointed into tmp_path."""
    monkeypatch.setenv("DISK_SWEEP", "0")
