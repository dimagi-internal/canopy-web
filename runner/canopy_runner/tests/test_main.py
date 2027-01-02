import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

from canopy_runner import sessions
from canopy_runner import cancel
from canopy_runner import failure_log
from canopy_runner import hooks
from canopy_runner import emdash
from canopy_runner import main as main_mod
from canopy_runner.config import Config
from canopy_runner.main import run_once


@pytest.fixture(autouse=True)
def _wake_off(monkeypatch):
    """Keep the RC3 wake listener inert so `main()`'s poll wait falls back to the
    plain time.sleep these loop tests patch to break the loop. Without this, an env
    that HAS websocket-client installed would give `main()` a live wake channel, the
    wait would block on the Event instead of time.sleep, the patched break would
    never fire, and the loop would hang — the exact 6h CI hang, made env-dependent."""
    import threading

    import canopy_runner.wake as wake_mod

    class _InertWaker:
        def __init__(self, *a, **k):
            self.event = threading.Event()

        def start(self) -> bool:
            return False

        def stop(self) -> None:
            pass

    monkeypatch.setattr(wake_mod, "WakeListener", _InertWaker)


@pytest.fixture()
def db(tmp_path: Path) -> str:
    """A minimal emdash DB — just the read surface (tasks + projects). The runner never
    writes it; the surviving tests that take this fixture don't even read it (they
    monkeypatch the reads), they only need a valid emdash_db path."""
    path = tmp_path / "emdash4.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL, deleted_at TEXT);
        CREATE TABLE tasks (
          id TEXT PRIMARY KEY, project_id TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
          archived_at TEXT, last_interacted_at TEXT,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP NOT NULL, type TEXT DEFAULT 'task' NOT NULL,
          deleted_at TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    return str(path)


class FakeClient:
    def __init__(self):
        self.heartbeats = []
        self.reported_sessions = []

    def heartbeat(self, runner_id, active_turn_ids, degraded=False, note="", **kw):
        self.heartbeats.append((runner_id, list(active_turn_ids), degraded, note))
        return {"status": "degraded" if degraded else "online"}

    def claim(self, runner_id, paused_agents=None):
        return None

    def report_sessions(self, runner_id, sessions, archived=None, complete=False):
        self.reported_sessions.append((runner_id, sessions, archived))


def _cfg(db, tmp_path):
    return Config(
        base_url="http://x", token="t", runner_id="r-1", emdash_db=db,
        state_path=str(tmp_path / "state.json"),
    )


# --- the pause ---


def test_global_pause_sentinel_blocks_claiming(tmp_path, monkeypatch):
    """Paused = no work, no tokens: the loop keeps heartbeating and claims nothing."""
    cfg_path = tmp_path / "runner.json"
    cfg_path.write_text(json.dumps({
        "base_url": "http://x", "token": "t", "runner_id": "r-1",
        "emdash_db": str(tmp_path / "e.db"), "poll_seconds": 1,
        "report_errors": False,
    }))
    (tmp_path / "PAUSED").touch()  # the sentinel main() watches, next to the config

    calls = []

    class RecordingClient:
        def __init__(self, base_url, token):
            pass

        def heartbeat(self, *a, **k):
            calls.append("heartbeat")
            return {}

        def claim(self, *a, **k):
            calls.append("claim")
            return None

        def set_paused(self, runner_id, paused, note=""):
            # The local sentinel is now pushed UP as a command on the one shared
            # pause state, rather than being a second state the server never hears
            # about. Recorded so the assertion below can prove it happened.
            calls.append(f"set_paused:{paused}")
            return {"paused": paused}

    class StopLoopError(Exception):
        pass

    def stop(_seconds):
        raise StopLoopError

    monkeypatch.setattr(main_mod, "Client", RecordingClient)
    monkeypatch.setattr(time, "sleep", stop)
    monkeypatch.setattr(sys, "argv", ["canopy-runner", "run", "--config", str(cfg_path)])

    with pytest.raises(StopLoopError):
        main_mod.main()

    assert "heartbeat" in calls  # still alive-but-idle to the control plane
    assert "claim" not in calls
    # ...and the local pause reached the control plane, so the SERVER also stops
    # routing to this box. Before, a local sentinel was invisible up there: the
    # runner kept reporting online+ready and every status-based check waved it
    # through as a candidate.
    assert "set_paused:True" in calls


def test_the_loop_never_fires_schedules(tmp_path, monkeypatch):
    """canopy-web fires every schedule itself (apps/harness/schedule_clock.py): the
    loop makes no schedule call, so a client without one runs a full tick."""
    cfg_path = tmp_path / "runner.json"
    cfg_path.write_text(json.dumps({
        "base_url": "http://x", "token": "t", "runner_id": "r-1",
        "emdash_db": str(tmp_path / "e.db"), "poll_seconds": 1,
        "report_errors": False,
    }))
    calls = []

    class RecordingClient:
        def __init__(self, base_url, token):
            pass

        def __getattr__(self, name):
            if "schedule" in name:
                pytest.fail(f"the loop called {name}")
            raise AttributeError(name)

        def heartbeat(self, *a, **k):
            calls.append("heartbeat")
            return {}

        def claim(self, *a, **k):
            calls.append("claim")
            return None

    class StopLoopError(Exception):
        pass

    monkeypatch.setattr(main_mod, "Client", RecordingClient)
    monkeypatch.setattr(time, "sleep", lambda _s: (_ for _ in ()).throw(StopLoopError()))
    monkeypatch.setattr(sys, "argv", ["canopy-runner", "run", "--config", str(cfg_path)])

    with pytest.raises(StopLoopError):
        main_mod.main()

    assert "heartbeat" in calls


# --------------------------------------------------------------------------------------
# drain_one — the "take a single turn" primitive
# --------------------------------------------------------------------------------------

def _cdp_cfg(tmp_path):
    return Config(
        base_url="http://x", token="t", runner_id="r-1",
        emdash_db=str(tmp_path / "e.db"),
    )


class _CdpClient:
    def __init__(self, turn):
        self._turn = turn
        self.beats = 0
        self.claims = 0

    def heartbeat(self, runner_id, active, host="", **kw):
        self.beats += 1

    def claim(self, runner_id, paused_agents=None):
        self.claims += 1
        return self._turn


def test_drain_one_runs_exactly_one_turn_without_polling(monkeypatch, tmp_path):
    """The single-turn primitive: heartbeat → claim ONE → execute, and NEVER poll the
    inbox — that side effect are exactly what --once has and
    --drain-one deliberately avoids, so a single turn can't spawn work you didn't ask for."""
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: True)
    monkeypatch.setattr("canopy_runner.cdp_control.host_id", lambda: "u@h")
    monkeypatch.setattr(main_mod, "_paused_agents", lambda c: set())
    monkeypatch.setattr(main_mod, "_maybe_check_inboxes",
                        lambda *a, **k: pytest.fail("drain_one must NOT poll the inbox"))
    seen = {}
    monkeypatch.setattr(
        "canopy_runner.execute.execute_turn",
        lambda cfg, client, rid, turn, cancel_check=None: seen.update(turn=turn) or f"reused:{turn['id']}",
    )

    client = _CdpClient({"id": "t-9", "agent_slug": "eva"})
    assert main_mod.drain_one(_cdp_cfg(tmp_path), client) == "reused:t-9"
    assert seen["turn"]["id"] == "t-9"
    assert client.beats == 1 and client.claims == 1


def test_claim_and_execute_threads_cancel_check_and_evicts_on_return(tmp_path, monkeypatch):
    """The RC-cancel seam: _claim_and_execute must pass a cancel_check that reflects
    CANCELLED_TURNS membership down to execute_turn, and must discard the turn id from
    CANCELLED_TURNS once execute_turn returns — otherwise a reused turn id would read
    as perpetually cancelled for whichever NEXT turn happens to reclaim it."""
    from types import SimpleNamespace

    from canopy_runner import execute

    class _FakeClient:
        def claim(self, runner_id, paused_agents=None):
            return {"id": "t-9", "agent_slug": "eva"}

        def fail_turn(self, turn_id, note):
            pass

    seen = {}

    def fake_execute_turn(cfg, client, rid, turn, cancel_check=None):
        seen["cancel_check"] = cancel_check
        seen["cancelled_at_call_time"] = cancel_check("t-9") if cancel_check else None
        return f"cancelled:{turn['id']}"

    monkeypatch.setattr(execute, "execute_turn", fake_execute_turn)
    cfg = SimpleNamespace(runner_id="r-1", state_path=str(tmp_path / "runner-state.json"))
    cancel.CANCELLED_TURNS.add("t-9")
    try:
        assert main_mod._claim_and_execute(cfg, _FakeClient(), paused=set()) == "cancelled:t-9"
        assert seen["cancelled_at_call_time"] is True
        assert "t-9" not in cancel.CANCELLED_TURNS
    finally:
        cancel.CANCELLED_TURNS.discard("t-9")  # don't leak into other tests


def test_claim_and_execute_evicts_from_cancelled_turns_even_if_execute_turn_crashes(tmp_path, monkeypatch):
    """The discard runs in a finally — a crashing turn must not leave its id stuck in
    CANCELLED_TURNS forever (it would poison every future turn that reuses that id)."""
    from types import SimpleNamespace

    from canopy_runner import execute

    class _FakeClient:
        def __init__(self):
            self.failed = []

        def claim(self, runner_id, paused_agents=None):
            return {"id": "t-crash", "agent_slug": "eva"}

        def fail_turn(self, turn_id, note):
            self.failed.append((turn_id, note))

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(execute, "execute_turn", _boom)
    cfg = SimpleNamespace(runner_id="r-1", state_path=str(tmp_path / "runner-state.json"))
    cancel.CANCELLED_TURNS.add("t-crash")
    try:
        result = main_mod._claim_and_execute(cfg, _FakeClient(), paused=set())
        assert result == "failed:t-crash"
        assert "t-crash" not in cancel.CANCELLED_TURNS
    finally:
        cancel.CANCELLED_TURNS.discard("t-crash")


def test_drain_one_idle_when_nothing_queued(monkeypatch, tmp_path):
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: True)
    monkeypatch.setattr("canopy_runner.cdp_control.host_id", lambda: "u@h")
    monkeypatch.setattr(main_mod, "_paused_agents", lambda c: set())
    monkeypatch.setattr("canopy_runner.execute.execute_turn",
                        lambda *a, **k: pytest.fail("nothing queued — must not execute"))
    assert main_mod.drain_one(_cdp_cfg(tmp_path), _CdpClient(None)) == "idle"


def test_drain_one_honours_per_agent_pause_via_claim(monkeypatch, tmp_path):
    """Per-agent pauses ARE respected — the paused set is passed to claim, which the
    server uses to exclude that agent's turns."""
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: True)
    monkeypatch.setattr("canopy_runner.cdp_control.host_id", lambda: "u@h")
    monkeypatch.setattr(main_mod, "_paused_agents", lambda c: {"eva"})
    passed = {}

    class C(_CdpClient):
        def claim(self, runner_id, paused_agents=None):
            passed["paused"] = paused_agents
            return None

    main_mod.drain_one(_cdp_cfg(tmp_path), C(None))
    assert passed["paused"] == ["eva"]


def test_drain_one_refuses_to_claim_when_cdp_down(monkeypatch, tmp_path):
    """The self-heal reaches the single-turn primitive too: claiming with emdash down
    would immediately fail (burn) the turn, so drain_one refuses instead. It must ALSO
    report ready=False on this heartbeat — otherwise the server keeps showing the runner
    as "ready" while it can't actually execute anything."""
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: False)
    monkeypatch.setattr("canopy_runner.cdp_control.host_id", lambda: "u@h")
    monkeypatch.setattr(main_mod, "_paused_agents", lambda c: set())

    class C(_CdpClient):
        def __init__(self):
            super().__init__(None)
            self.degraded = None
            self.ready = None
            self.ready_note = None

        def heartbeat(self, runner_id, active, degraded=False, note="", host="",
                      ready=True, ready_note="", code_branch="", code_version="",
                      code_sha="", mailboxes_readable=None, health=None):
            self.beats += 1
            self.degraded = degraded
            self.ready = ready
            self.ready_note = ready_note

        def claim(self, runner_id, paused_agents=None):
            pytest.fail("must NOT claim a turn while CDP is down")

    c = C()
    assert main_mod.drain_one(_cdp_cfg(tmp_path), c) == "cdp_down"
    assert c.degraded is True  # surfaced as degraded to the control plane
    assert c.ready is False  # must NOT default to True while CDP is unreachable
    assert c.ready_note  # a human-readable reason accompanies it


# --------------------------------------------------------------------------------------
# CDP preflight — don't claim (and burn) a turn when emdash's CDP is unreachable
# --------------------------------------------------------------------------------------


class _CdpLoopClient:
    """A CDP-path fake: records heartbeats (degraded flag) and how many times claim ran."""

    def __init__(self, turns=None):
        self.turns = list(turns or [])
        self.claims = 0
        self.heartbeats = []

    def heartbeat(self, runner_id, active, degraded=False, note="", host="",
                  ready=True, ready_note="", code_branch="", code_version="",
                  code_sha="", projects=None, mailboxes_readable=None, health=None):
        self.heartbeats.append({"degraded": degraded, "note": note,
                                "ready": ready, "ready_note": ready_note,
                                "code_version": code_version, "code_sha": code_sha,
                                "projects": projects, "health": health})

    def report_sessions(self, runner_id, sessions, archived=None, complete=False):
        pass

    def claim(self, runner_id, paused_agents=None):
        self.claims += 1
        return self.turns.pop(0) if self.turns else None


def _cdp_loop_cfg(tmp_path):
    # no mailboxes so the inbox poll is a no-op.
    return Config(
        base_url="http://x", token="t", runner_id="r-1",
        emdash_db=str(tmp_path / "e.db"),
    )


@pytest.fixture(autouse=True)
def _reset_cdp_throttle():
    """The CDP-down throttle is module-level (one WARNING per outage over the loop's
    lifetime) — reset it around every test so ordering can't leak signalled state."""
    main_mod._reset_cdp_health_state()
    yield
    main_mod._reset_cdp_health_state()


def _stub_cdp(monkeypatch, healthy):
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: healthy)
    monkeypatch.setattr("canopy_runner.cdp_control.host_id", lambda: "u@h")
    monkeypatch.setattr(emdash, "list_open_sessions", lambda db: [])


def test_cdp_healthy_claims_and_executes(monkeypatch, tmp_path):
    _stub_cdp(monkeypatch, healthy=True)
    monkeypatch.setattr(
        "canopy_runner.execute.execute_turn",
        lambda cfg, client, rid, turn, cancel_check=None: f"created:{turn['id']}:task",
    )
    client = _CdpLoopClient(turns=[{"id": "t-1", "agent_slug": "eva"}])
    assert run_once(_cdp_loop_cfg(tmp_path), client) == "created:t-1:task"
    assert client.claims == 1
    assert client.heartbeats[-1]["degraded"] is False  # healthy heartbeat


def test_a_healthy_tick_reports_the_repos_this_box_can_drive(monkeypatch, tmp_path):
    """The heartbeat carries `projects`, or the box never tells anyone what it has
    and `capabilities.projects` is a list somebody typed once. This cfg's emdash DB does not exist — a true "no emdash here",
    which reports [] rather than omitting: the runner is CLAIMING on this path, and
    [] is an answer where None is a refusal to answer."""
    _stub_cdp(monkeypatch, healthy=True)
    monkeypatch.setattr(
        "canopy_runner.execute.execute_turn",
        lambda cfg, client, rid, turn, cancel_check=None: "created:t-1:task",
    )
    client = _CdpLoopClient(turns=[{"id": "t-1", "agent_slug": "eva"}])
    run_once(_cdp_loop_cfg(tmp_path), client)
    assert client.heartbeats[-1]["projects"] == []


def test_an_unreadable_emdash_omits_projects_rather_than_reporting_none_at_all(
    monkeypatch, tmp_path
):
    """The safety property, at the wiring level. A read failure must send NOTHING
    (server keeps its list), never [] (server blanks it and every repo turn on this
    runner becomes unclaimable)."""
    _stub_cdp(monkeypatch, healthy=True)
    monkeypatch.setattr(
        emdash, "list_projects",
        lambda db: (_ for _ in ()).throw(emdash.EmdashReadError("drift")),
    )
    monkeypatch.setattr(
        "canopy_runner.execute.execute_turn",
        lambda cfg, client, rid, turn, cancel_check=None: "created:t-1:task",
    )
    client = _CdpLoopClient(turns=[{"id": "t-1", "agent_slug": "eva"}])
    run_once(_cdp_loop_cfg(tmp_path), client)
    assert client.heartbeats[-1]["projects"] is None


def test_cdp_unhealthy_skips_claim_and_burns_nothing(monkeypatch, tmp_path):
    """The core acceptance criterion: with emdash down a tick claims ZERO turns and
    produces ZERO failed turns — queued turns stay queued."""
    _stub_cdp(monkeypatch, healthy=False)
    monkeypatch.setattr("canopy_runner.execute.execute_turn",
                        lambda *a, **k: pytest.fail("must NOT execute while CDP is down"))
    client = _CdpLoopClient(turns=[{"id": "t-1", "agent_slug": "eva"}])
    assert run_once(_cdp_loop_cfg(tmp_path), client) == "cdp_down"
    assert client.claims == 0  # nothing claimed -> nothing burned
    assert client.heartbeats[-1]["degraded"] is True  # surfaced as degraded, every tick


def test_cdp_unhealthy_heartbeat_still_reports_health(monkeypatch, tmp_path):
    """A refresh finishes with emdash down too; unreported, the server keeps the old canopy
    version and asks for the same refresh again. A new report goes out at once."""
    _stub_cdp(monkeypatch, healthy=False)
    health = {"canopy_version": "0.2.1", "bootstrapped_at": 1.0, "checked_at": 1.0, "checks": []}
    monkeypatch.setattr(main_mod, "_laptop_health", lambda cfg: dict(health))
    client, cfg = _CdpLoopClient(), _cdp_loop_cfg(tmp_path)
    run_once(cfg, client)
    assert client.heartbeats[-1]["degraded"] is True
    assert client.heartbeats[-1]["health"] == health
    health["checked_at"] = 2.0  # only looked again: nothing to say before the cadence
    run_once(cfg, client)
    assert len(client.heartbeats) == 1
    health.update(canopy_version="0.2.2", bootstrapped_at=2.0)
    run_once(cfg, client)
    assert len(client.heartbeats) == 2
    assert client.heartbeats[-1]["health"]["canopy_version"] == "0.2.2"


def test_cdp_unhealthy_heartbeat_reports_not_ready(monkeypatch, tmp_path):
    """The proactive case this whole feature exists for: a CDP-down runner must read as
    NOT ready on the server, not just "degraded"."""
    _stub_cdp(monkeypatch, healthy=False)
    client = _CdpLoopClient()
    run_once(_cdp_loop_cfg(tmp_path), client)
    hb = client.heartbeats[-1]
    assert hb["ready"] is False
    assert hb["ready_note"]  # a human-readable reason accompanies it


def test_cdp_down_still_polls_inbox(monkeypatch, tmp_path):
    """Inbound work must keep ENQUEUING while CDP is down — only the claim is gated."""
    _stub_cdp(monkeypatch, healthy=False)
    ran = {}
    monkeypatch.setattr(main_mod, "_maybe_check_inboxes",
                        lambda *a, **k: ran.__setitem__("inbox", True))
    run_once(_cdp_loop_cfg(tmp_path), _CdpLoopClient())
    assert ran == {"inbox": True}


def test_the_claim_runs_before_the_reporting_sweep(monkeypatch, tmp_path):
    """On a lossy link every canopy-web call can take
    its full timeout, so status reports ahead of the claim held a Slack turn queued
    for 162s. The claim must come first; the sweep still runs after it."""
    _stub_cdp(monkeypatch, healthy=True)
    order = []
    for name in ("sync_session_streams", "drain_menu_answers", "drain_closes",
                 "drain_backfills"):
        monkeypatch.setattr(f"canopy_runner.streams.{name}",
                            lambda *a, _n=name, **k: order.append(_n))
    monkeypatch.setattr(sessions, "maybe_report_sessions",
                        lambda *a, **k: order.append("sessions"))

    class C(_CdpLoopClient):
        def claim(self, runner_id, paused_agents=None):
            order.append("claim")
            return None

    assert run_once(_cdp_loop_cfg(tmp_path), C()) == "idle"
    assert order == ["claim", "sessions", "sync_session_streams", "drain_menu_answers",
                     "drain_closes", "drain_backfills"]


def test_a_failing_status_step_does_not_cost_the_claim(monkeypatch, tmp_path):
    """A connection reset in any non-claim step must not crash run_once: a crashed
    tick claims nothing."""
    _stub_cdp(monkeypatch, healthy=True)

    def boom(*a, **k):
        raise ConnectionResetError(54, "Connection reset by peer")

    for target in ("canopy_runner.chat_pump.pump_chat_bridges",
                   "canopy_runner.session_interrupt.drain",
                   "canopy_runner.streams.sync_session_streams",
                   "canopy_runner.streams.drain_backfills"):
        monkeypatch.setattr(target, boom)
    monkeypatch.setattr(main_mod, "_maybe_check_inboxes", boom)
    monkeypatch.setattr(sessions, "maybe_report_sessions", boom)
    monkeypatch.setattr(
        "canopy_runner.execute.execute_turn",
        lambda cfg, client, rid, turn, cancel_check=None: f"created:{turn['id']}:task",
    )
    client = _CdpLoopClient(turns=[{"id": "t-1", "agent_slug": "hal"}])
    assert run_once(_cdp_loop_cfg(tmp_path), client) == "created:t-1:task"
    assert client.claims == 1


def test_cdp_recovery_drains_the_backlog(monkeypatch, tmp_path):
    """When emdash comes back, the next tick claims + drains the queued turn normally."""
    _stub_cdp(monkeypatch, healthy=False)
    monkeypatch.setattr(
        "canopy_runner.execute.execute_turn",
        lambda cfg, client, rid, turn, cancel_check=None: f"reused:{turn['id']}",
    )
    cfg = _cdp_loop_cfg(tmp_path)
    client = _CdpLoopClient(turns=[{"id": "t-1", "agent_slug": "eva"}])

    assert run_once(cfg, client) == "cdp_down"  # down: the queued turn waits
    assert client.claims == 0

    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: True)  # emdash returns
    assert run_once(cfg, client) == "reused:t-1"  # back: drains the backlog
    assert client.claims == 1


def test_cdp_down_warning_is_throttled_to_one(monkeypatch, tmp_path, caplog):
    """A single throttled surface signal after sustained downtime — NOT per-tick spam.
    The degraded heartbeat fires on the transition and then on its cadence; the WARNING once."""
    _stub_cdp(monkeypatch, healthy=False)
    cfg = _cdp_loop_cfg(tmp_path)
    client = _CdpLoopClient()
    caplog.set_level("WARNING", logger="canopy_runner")
    ticks = main_mod.CDP_DOWN_SIGNAL_TICKS + 5
    for _ in range(ticks):
        run_once(cfg, client)
    warns = [r for r in caplog.records if "CDP unreachable" in r.getMessage()]
    assert len(warns) == 1  # ONE loud log despite many down ticks
    assert len(client.heartbeats) == 1  # ...and one degraded heartbeat inside the cadence
    assert all(h["degraded"] for h in client.heartbeats)


def test_heartbeat_follows_its_cadence_not_the_tick(monkeypatch, tmp_path):
    """A healthy box beats once per `heartbeat_seconds`, reusing the reply between."""
    _stub_cdp(monkeypatch, healthy=True)
    clock = [1000.0]
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: clock[0])
    cfg = _cdp_loop_cfg(tmp_path)
    client = _CdpLoopClient()
    for _ in range(5):
        run_once(cfg, client)
        clock[0] += 5
    assert len(client.heartbeats) == 1
    clock[0] += cfg.heartbeat_seconds
    run_once(cfg, client)
    assert len(client.heartbeats) == 2


def test_a_change_in_what_the_heartbeat_reports_beats_at_once(monkeypatch, tmp_path):
    """Losing emdash is reported on the tick it happens, not at the next cadence."""
    _stub_cdp(monkeypatch, healthy=True)
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: 1000.0)
    cfg = _cdp_loop_cfg(tmp_path)
    client = _CdpLoopClient()
    run_once(cfg, client)
    _stub_cdp(monkeypatch, healthy=False)
    run_once(cfg, client)
    assert [h["degraded"] for h in client.heartbeats] == [False, True]


def test_a_local_pause_survives_the_reused_reply(monkeypatch, tmp_path):
    """A pause pushed up between beats is not undone by the older reply's `paused`."""
    _stub_cdp(monkeypatch, healthy=True)
    monkeypatch.setattr(main_mod.time, "monotonic", lambda: 1000.0)
    cfg = _cdp_loop_cfg(tmp_path)

    class C(_CdpLoopClient):
        def set_paused(self, runner_id, paused, note=""):
            return {"paused": paused}

    client = C()
    assert run_once(cfg, client) == "idle"
    sentinel, _mirror = main_mod._pause_paths(cfg)
    sentinel.touch()
    assert run_once(cfg, client) == "paused"  # the edge is pushed up
    assert run_once(cfg, client) == "paused"  # ...and the reused reply keeps it
    assert sentinel.exists()
    assert len(client.heartbeats) == 1


def test_cdp_recovery_logs_once_and_rearms(monkeypatch, tmp_path, caplog):
    """After recovery the throttle re-arms, so a SECOND outage warns again (not muted forever)."""
    cfg = _cdp_loop_cfg(tmp_path)
    client = _CdpLoopClient()
    caplog.set_level("INFO", logger="canopy_runner")

    _stub_cdp(monkeypatch, healthy=False)
    for _ in range(main_mod.CDP_DOWN_SIGNAL_TICKS):
        run_once(cfg, client)
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: True)
    run_once(cfg, client)  # recovery — logs "healthy again" and re-arms the throttle
    assert any("healthy again" in r.getMessage() for r in caplog.records)

    caplog.clear()
    monkeypatch.setattr("canopy_runner.cdp_control.cdp_healthy", lambda **k: False)
    for _ in range(main_mod.CDP_DOWN_SIGNAL_TICKS):
        run_once(cfg, client)
    assert sum("CDP unreachable" in r.getMessage() for r in caplog.records) == 1  # warns again


def test_maybe_report_sessions_throttled(db, tmp_path, monkeypatch):
    """When nothing changes, the EXPENSIVE session report (up to session_tail_count
    transcript reads + POST) runs at most every session_report_seconds — the cheap
    change-check (list_open_sessions) runs every tick, but the report is heartbeat-only
    absent a real change. (A transcript that GREW would report immediately — that's the
    live path, covered in test_session_report_live.)"""
    from canopy_runner import transcript
    cfg = _cfg(db, tmp_path)  # session_report_seconds defaults to 10
    calls = []
    monkeypatch.setattr(emdash, "list_open_sessions", lambda p, limit=30: [])  # no sessions -> no change
    monkeypatch.setattr(transcript, "attach_recent_tail", lambda *a, **k: calls.append(1))
    sessions._last_session_report = 0.0
    clock = [1000.0]
    now = lambda: clock[0]
    client = FakeClient()
    sessions.maybe_report_sessions(cfg, client, now_fn=now)   # first tick -> reports
    sessions.maybe_report_sessions(cfg, client, now_fn=now)   # within window -> skipped
    clock[0] += cfg.session_report_seconds + 1
    sessions.maybe_report_sessions(cfg, client, now_fn=now)   # window elapsed -> reports
    assert len(calls) == 2


# --- Best-effort failure visibility ----------------------------------------


def test_repeated_backfill_failures_are_warned_not_swallowed(caplog):
    """A hard 500 on EVERY backfill attempt for one session (a NUL byte in the
    transcript) must not be invisible in the runner log. A failure that repeats means stuck, not flaky, and must be visible."""
    import logging

    failure_log._failures.clear()
    with caplog.at_level(logging.WARNING, logger="canopy_runner"):
        failure_log.note_failure("backfill:s1", "backfill post")
        assert "attempt 1" in caplog.text
        caplog.clear()
        # Quiet in between, so a stuck session can't drown the log...
        for _ in range(failure_log._REWARN_EVERY - 2):
            failure_log.note_failure("backfill:s1", "backfill post")
        assert caplog.text == ""
        # ...but it re-surfaces, so it can't be forgotten either.
        failure_log.note_failure("backfill:s1", "backfill post")
        assert f"attempt {failure_log._REWARN_EVERY}" in caplog.text


def test_recovery_clears_the_streak_and_says_so(caplog):
    import logging

    failure_log._failures.clear()
    failure_log.note_failure("stream:s1", "stream post")
    with caplog.at_level(logging.INFO, logger="canopy_runner"):
        failure_log.note_success("stream:s1")
    assert "recovered after 1" in caplog.text
    assert "stream:s1" not in failure_log._failures


def test_success_with_no_prior_failure_is_silent(caplog):
    import logging

    failure_log._failures.clear()
    with caplog.at_level(logging.INFO, logger="canopy_runner"):
        failure_log.note_success("stream:s1")
    assert caplog.text == ""


# -- answering a blocked agent's dialog from the web -------------------------

class _FakeMenuCDP:
    """Stands in for emdash over CDP."""

    def __init__(self, screen):
        self.screen = screen
        self.sent = []

    def read_terminal(self, task, *, port=9222, project=""):
        return self.screen

    def send_keys(self, task, keys, *, port=9222, project=""):
        self.sent.append((task, keys))
        return {"ok": True}


DIALOG = """\
 Bash command
   rm target.txt
 Do you want to proceed?
 ❯ 1. Yes
   2. No
 Esc to cancel · Tab to amend
"""

NO_DIALOG = """\
⏺ Bash(rm target.txt)
  ⎿  Waiting…
❯
  ⏵⏵ auto mode on
"""


def test_answering_presses_the_option(monkeypatch):
    fake = _FakeMenuCDP(DIALOG)
    monkeypatch.setattr(hooks, "cdp_control", fake)
    hooks.answer_menu("agent-task", 1, project="hal")
    assert fake.sent == [("agent-task", ["1", "\r"])]


def test_refusing_sends_escape(monkeypatch):
    fake = _FakeMenuCDP(DIALOG)
    monkeypatch.setattr(hooks, "cdp_control", fake)
    hooks.answer_menu("agent-task", None, project="hal")
    assert fake.sent == [("agent-task", ["\x1b"])]


def test_a_stale_answer_is_dropped_rather_than_typed(monkeypatch):
    """The dialog can vanish between the phone rendering it and a thumb reaching
    it. A NUMBER typed at a session no longer showing a menu lands in its PROMPT,
    where the agent reads it as an instruction."""
    fake = _FakeMenuCDP(NO_DIALOG)
    monkeypatch.setattr(hooks, "cdp_control", fake)
    hooks.answer_menu("agent-task", 1, project="hal")
    assert fake.sent == []


def test_an_option_not_on_the_dialog_is_dropped(monkeypatch):
    """The menu on screen may have changed shape since it was rendered."""
    fake = _FakeMenuCDP(DIALOG)
    monkeypatch.setattr(hooks, "cdp_control", fake)
    hooks.answer_menu("agent-task", 7, project="hal")
    assert fake.sent == []


def test_the_hook_listener_never_reads_the_screen_by_itself(monkeypatch, tmp_path):
    """Reading a session's screen drives emdash over CDP, and `openTask` CLICKS
    the task and focuses its terminal. Wired to a hook, that yanked emdash to
    whatever agent had just asked for input — mid-typing. Nothing on the hook path may steal focus.
    """
    cfg = Config(base_url="http://x", token="t", runner_id="r",
                 emdash_db=str(tmp_path / "emdash.db"),
                 hook_port=8799, forward_sessions=True)
    captured = {}

    class _Listener:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            # `start()` may re-home to a free port when the configured one is
            # held, so the caller installs `listener.port`, not `cfg.hook_port`.
            self.port = kwargs.get("port")

        def bind_sender(self, _s):
            pass

        def start(self):
            pass

    import canopy_runner.hook_listener as hl
    monkeypatch.setattr(hl, "HookListener", _Listener)
    monkeypatch.setattr(hooks.hook_install, "install", lambda *a, **k: True)
    monkeypatch.setattr(main_mod.Path, "home", classmethod(lambda cls: tmp_path))

    class _Client:
        def post_session_stream(self, *a, **k):
            pass

    hooks.start_hook_listener(cfg, _Client())
    assert "read_menu" not in captured or captured["read_menu"] is None
