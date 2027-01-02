"""Shared safety net for the runner's suite.

host_id() PERSISTS its ownership pin to ~/.canopy/host-id (it must be stable across
restarts — see cdp_control.host_id). That makes it the one function here with a side
effect outside the repo, and it is reached INDIRECTLY: any test that drives the main
loop hits it via heartbeat(host=host_id()). Un-isolated, the suite writes the pin into
the developer's real home — and when the test user differs from the user the daemon runs
as (CI, sudo, a sandboxed agent), it poisons that pin with an identity the daemon then
adopts, silently breaking session-reuse ownership.

So redirect the pin to tmp for EVERY test, not just the ones that mean to touch it.
"""
import importlib.util
import socketserver
import sys
import time

import pytest
from windows_traps import *  # noqa: F403 — what fails on Windows fails here too

if _missing := [name for name in ("canopy_transcript", "canopy_cron", "canopy_sdk") if importlib.util.find_spec(name) is None]:
    raise SystemExit(f"This Python has no {', '.join(_missing)}. Run the tests with: uv run --extra dev pytest")

from canopy_runner import cdp_control, execute  # noqa: E402: it needs the packages

# A fake server's shutdown() waits for serve_forever to look at its flag, by default every half second.
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)

_REAL_SLEEP = time.sleep


def _short_sleep(seconds):
    """The runner's own pauses between looks (up to 2 s) end at once here; a test's own sleep is kept."""
    ours = sys._getframe(1).f_globals.get("__name__", "").startswith("canopy_runner.")
    _REAL_SLEEP(min(seconds, 0.02) if ours else seconds)


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(time, "sleep", _short_sleep)
    # A box with no emdash worktree to find gives up looking after this long: 10 s for real.
    monkeypatch.setattr(execute, "NATIVE_WAIT_SECONDS", 0.2)


@pytest.fixture(autouse=True)
def _isolate_host_pin(monkeypatch, tmp_path):
    monkeypatch.setattr(cdp_control, "HOST_ID_PATH", tmp_path / "host-id")


@pytest.fixture(autouse=True)
def _no_real_adapter_install(monkeypatch):
    """An emdash heartbeat starts a background ACP adapter install (desktop._kick_adapter). A test that drives the main loop must never run a real npm install;
    the tests of that install reset the flag themselves."""
    from canopy_runner import desktop
    monkeypatch.setattr(desktop, "_adapter_kicked", True)


@pytest.fixture(autouse=True)
def _no_real_device_key_enrollment(monkeypatch, request):
    """main() enrolls this machine's device key in the background by running the real
    `canopy vault device --enroll` (Canopy Vault). A test that drives main()
    must never register the developer's key with a real canopy-web; the module's own
    tests opt out of this stub."""
    if request.module.__name__.endswith("test_device_key"):
        return
    from canopy_runner import device_key
    monkeypatch.setattr(device_key, "start", lambda cfg, **kw: None)


@pytest.fixture(autouse=True)
def _no_real_cli_refresh(monkeypatch, request):
    """main() starts a background check that can `uv tool install --reinstall` the
    developer's real canopy CLI. Never from a test; the module's own tests opt out."""
    if request.module.__name__.endswith("test_cli_refresh"):
        return
    from canopy_runner import cli_refresh
    monkeypatch.setattr(cli_refresh, "start", lambda **kw: None)


@pytest.fixture(autouse=True)
def _no_real_sidecar_install(monkeypatch):
    """main() installs the CDP sidecar's node deps when they are missing — a real
    `npm install` through `subprocess.run(timeout=...)`. Missing is the normal state
    of a fresh checkout (CI), so a test driving main() ran npm from inside the test.
    Worse, the loop tests patch `time.sleep` to break the loop, and
    `subprocess.run`'s wait polls with `time.sleep` whenever npm has closed its
    pipes but not yet exited: then the patched sleep fired INSIDE the install,
    before the first heartbeat, and the test saw no calls at all. Whether that
    window was hit depended on scheduling, so it failed only under load.
    `cdp_control.ensure_sidecar_deps` keeps its own tests (test_cdp_control.py)."""
    from canopy_runner import main as main_mod
    monkeypatch.setattr(main_mod, "_provision_sidecar_or_warn", lambda: None)


@pytest.fixture(autouse=True)
def _isolate_desktop_runtime(monkeypatch, tmp_path):
    """The Claude desktop runtime keeps a session index under ~/.canopy/desktop. On a
    box that has run desktop sessions, a test reading the REAL index sees them: the
    router starts resolving sessions, the session report grows rows. Point every test
    at an empty tmp dir and the default runtime."""
    from canopy_runner import desktop
    monkeypatch.setattr(desktop, "DEFAULT_DIR", tmp_path / "canopy-desktop")
    monkeypatch.setattr(desktop, "_current", desktop.EMDASH)


@pytest.fixture(autouse=True)
def _no_real_transcripts(monkeypatch):
    """A reuse send now verifies delivery against the session's transcript, which
    resolves under the developer's real ~/.claude. Default it to "unresolvable" (the
    send proceeds unverified, as before) so no test reads a real session; tests of
    the verification itself point it at a tmp file."""
    from canopy_runner import execute
    monkeypatch.setattr(execute, "_resolve_transcript_path", lambda *a, **k: None)
    # And don't sit out _wait_for_transcript's 45s poll against a path that can never
    # resolve: a test that needs a transcript patches this with its tmp file.
    monkeypatch.setattr(execute, "_wait_for_transcript", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_real_mailbox_probe():
    """The mailbox probe shells out to `gog` (a real keyring read — on macOS it can
    pop a Keychain prompt) from any test that drives the loop. Park it for every
    test; the probe's own tests call `mailbox_probe.reset()` and inject a runner."""
    from canopy_runner import mailbox_probe
    mailbox_probe.reset()
    mailbox_probe._state["next_at"] = float("inf")
    yield
    mailbox_probe.reset()


@pytest.fixture(autouse=True)
def _no_real_login_probe(monkeypatch, request):
    """A signed-out box re-tests its login by running the real Claude Code CLI
    (`login_probe.run_probe`). Any test that marks a box signed out and computes
    readiness would spend a real prompt on the developer's login. Answer
    "unknown" instead; the probe's own tests inject the answer they need."""
    if request.module.__name__.endswith("test_login_probe"):
        return
    from canopy_runner import login_probe
    monkeypatch.setattr(login_probe, "run_probe", lambda cli: ("unknown", "probe stubbed in tests"))


@pytest.fixture(autouse=True)
def _fresh_typed_turns():
    """execute._TYPED_TURNS remembers, per process, every turn whose message was
    typed — so a re-claimed turn is never typed twice. Tests reuse turn ids ("t1"),
    so each starts with an empty memory. The same goes for the sessions it created
    (`_CREATED_TURNS`) and the links it still owes canopy (`_UNRECORDED`)."""
    from canopy_runner import execute
    registries = (execute._TYPED_TURNS, execute._CREATED_TURNS, execute._UNRECORDED)
    for reg in registries:
        reg.clear()
    yield
    for reg in registries:
        reg.clear()


@pytest.fixture(autouse=True)
def _isolate_user_settings(monkeypatch, tmp_path):
    """Never touch the developer's real ~/.claude/settings.json. A test that starts the
    hook listener installs the canopy hook there, pointed at the test's ephemeral port
    and nonce; on a runner box that would silently re-point every live session's hooks
    at a dead listener until the daemon's next tick noticed."""
    from canopy_runner import hooks
    monkeypatch.setattr(hooks, "user_settings_path", lambda: tmp_path / "claude-settings.json")


@pytest.fixture(autouse=True)
def _no_real_composer_reads(monkeypatch):
    """An unconfirmed send now LOOKS at the session before giving up
    (execute._recover_delivery), which shells out to the CDP sidecar. Default that
    look to "unreadable" — recovery then leaves the session alone and the turn fails
    exactly as it did before recovery existed — so no test drives a real emdash;
    tests of the recovery ladder fake the read."""
    def unreadable(*a, **k):
        raise cdp_control.CDPError("composer read not faked in this test")
    monkeypatch.setattr(cdp_control, "read_composer", unreadable)


@pytest.fixture(autouse=True)
def _fresh_startup_watch():
    """The startup-stall watch keeps the sessions canopy created at module
    level. Each test starts with an empty watch that is not saved to disk. Otherwise
    a CREATE in one test could mark a session in another test as stuck, and a test
    could write to the real ~/.canopy."""
    from canopy_runner import startup_watch
    startup_watch._reset_for_tests()
    yield
    startup_watch._reset_for_tests()


@pytest.fixture(autouse=True)
def _isolate_device_proof(monkeypatch, tmp_path):
    """With no canopy CLI the runner signs its own device proof (device_proof), reading
    ~/.canopy/device-key — and on a Mac running the Secure Enclave helper. No test may
    touch the developer's real key: point the key dir at tmp and the helper at nothing."""
    monkeypatch.setenv("CANOPY_DEVICE_KEY_DIR", str(tmp_path / "device-key"))
    monkeypatch.setenv("CANOPY_DEVICE_KEY_BIN", str(tmp_path / "no-helper"))


@pytest.fixture(autouse=True)
def _fresh_heartbeat_state():
    """run_once reuses its last heartbeat reply for `heartbeat_seconds`; every test
    starts with none sent, so its first tick beats."""
    from canopy_runner import main
    main._reset_heartbeat_state()
    main._control = None
    yield
    main._reset_heartbeat_state()
    main._control = None


@pytest.fixture(autouse=True)
def _isolate_claude_config(monkeypatch, tmp_path):
    """Never read or write the developer's real ~/.claude.json. A confined create
    records Claude Code trust for a stored agent's checkout there (claude_trust), and
    the native layer reads it to decide whether allow rules apply; on a runner box a
    test writing it would trust a folder for every live session."""
    from canopy_runner import claude_trust
    monkeypatch.setattr(claude_trust, "config_path", lambda: tmp_path / "claude.json")


@pytest.fixture(autouse=True)
def _no_real_canopy_versions(monkeypatch, request):
    """The heartbeat reports the installed canopy versions (`cli_refresh.versions`), which
    runs the real `canopy --version`: never in a test that drives the heartbeat. The
    module's own tests opt out of this stub."""
    if request.module.__name__.endswith("test_cli_refresh"):
        return
    from canopy_runner import cli_refresh
    monkeypatch.setattr(cli_refresh, "versions", lambda *a, **kw: {"canopy_version": "", "canopy_plugin_version": ""})


@pytest.fixture(autouse=True)
def _fresh_claim_hold():
    """update.HOLD lives as long as the daemon: each test starts with none in force."""
    from canopy_runner import update
    update.HOLD.reset()
    yield
    update.HOLD.reset()


@pytest.fixture(autouse=True)
def _isolate_update_state(monkeypatch, tmp_path):
    """The in-flight marker and the updater's last answer fall back to ~/.canopy for a
    config with no `state_path`. On a laptop running the real daemon a test writing there
    would answer for its live updater."""
    from pathlib import Path

    from canopy_runner import update
    real = update._busy_path

    def busy_path(cfg):
        p = real(cfg)
        return tmp_path / "canopy-home" / p.name if p.parent == Path.home() / ".canopy" else p
    monkeypatch.setattr(update, "_busy_path", busy_path)
