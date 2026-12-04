"""A box that always has a turn in flight still gets a newer runner: after half an hour
of `busy` the daemon stops claiming for a bounded while (`update.ClaimHold`)."""
import json
import types

import pytest

from canopy_runner import chat_bridge, desktop, main, provenance, readiness, update
from canopy_runner.client import ClientError
from canopy_runner.config import Config

NEW, OLD = "a" * 40, "b" * 40
T0 = 1_000_000.0
MIN = 60.0


@pytest.fixture()
def cfg(tmp_path):
    return Config(base_url="http://x", token="t", runner_id="r-1",
                  emdash_db=str(tmp_path / "e.db"), state_path=str(tmp_path / "state.json"))


@pytest.fixture()
def kicks(monkeypatch):
    seen = []
    monkeypatch.setattr(update, "_kickstart_updater", lambda: seen.append(1))
    monkeypatch.setattr(provenance, "code_sha", lambda: OLD)
    return seen


def _busy(cfg, *at, expected=NEW):
    for t in at:
        update.record(cfg, update.BUSY, expected, installed=OLD, now=t)


# --- how long it has been busy ----------------------------------------------

def _since(cfg):
    return json.loads(update._status_path(cfg).read_text())["busy_since"]


def test_busy_since_is_the_first_of_the_run(cfg):
    _busy(cfg, T0, T0 + 30 * MIN)
    assert _since(cfg) == T0
    update.record(cfg, update.UNKNOWN, "", now=T0 + 40 * MIN)      # a flaky check between
    _busy(cfg, T0 + 60 * MIN)
    assert _since(cfg) == T0


def test_an_idle_moment_or_a_long_silence_starts_the_run_again(cfg):
    _busy(cfg, T0)
    update.record(cfg, update.STALE, NEW, now=T0 + 10 * MIN)
    _busy(cfg, T0 + 20 * MIN)
    assert _since(cfg) == T0 + 20 * MIN
    later = T0 + 20 * MIN + update.UPDATER_SILENT_AFTER + 1        # the laptop slept
    _busy(cfg, later)
    assert _since(cfg) == later


# --- starting ---------------------------------------------------------------

def test_claiming_goes_on_until_busy_has_lasted(cfg, kicks):
    hold = update.ClaimHold()
    _busy(cfg, T0)
    assert not hold.check(cfg, 1, now=T0 + 29 * MIN)
    assert hold.check(cfg, 1, now=T0 + 30 * MIN) and hold.active
    assert kicks == [], "nothing is installed while a turn runs"


@pytest.mark.parametrize("why", ["idle", "held", "current code", "updater silent", "no answer"])
def test_no_hold_without_a_reason(cfg, kicks, monkeypatch, why):
    hold, now, carrying = update.ClaimHold(), T0 + 31 * MIN, 1
    if why != "no answer":
        _busy(cfg, T0)
    if why == "idle":
        carrying = 0
    elif why == "held":
        update._status_path(cfg).with_name("hold-updates").touch()
    elif why == "current code":
        monkeypatch.setattr(provenance, "code_sha", lambda: NEW)   # the answer is the old process's
    elif why == "updater silent":
        now = T0 + update.UPDATER_SILENT_AFTER + 1
    assert not hold.check(cfg, carrying, now=now)


# --- draining, then installing ----------------------------------------------

def _held(cfg):
    hold = update.ClaimHold()
    _busy(cfg, T0)
    start = T0 + 30 * MIN
    assert hold.check(cfg, 2, now=start)
    return hold, start


def test_once_drained_it_asks_the_updater_and_waits_out_the_install(cfg, kicks):
    hold, t = _held(cfg)
    assert hold.check(cfg, 1, now=t + 5 * MIN) and not kicks
    assert hold.check(cfg, 0, now=t + 6 * MIN) and len(kicks) == 1
    assert hold.check(cfg, 0, now=t + 6 * MIN + 5) and len(kicks) == 1, "not once a tick"
    update.record(cfg, update.STALE, NEW, installed=OLD, now=t + 7 * MIN)
    assert hold.check(cfg, 0, now=t + 20 * MIN) and len(kicks) == 1, "installing: leave it be"


def test_a_long_turn_cannot_silence_the_runner(cfg, kicks):
    hold, t = _held(cfg)
    assert hold.check(cfg, 1, now=t + 14 * MIN)
    assert not hold.check(cfg, 1, now=t + 15 * MIN) and not hold.active
    _busy(cfg, t + 16 * MIN)
    assert not hold.check(cfg, 1, now=t + 60 * MIN), "claims normally for an hour"
    _busy(cfg, t + 74 * MIN)
    assert hold.check(cfg, 1, now=t + 75 * MIN), "then tries again"
    assert kicks == []


def test_an_updater_that_never_answers_releases_it(cfg, monkeypatch, kicks):
    def broken():
        raise OSError("no such job")
    monkeypatch.setattr(update, "_kickstart_updater", broken)
    hold, t = _held(cfg)
    assert hold.check(cfg, 0, now=t)
    assert hold.check(cfg, 0, now=t + 4 * MIN)
    assert not hold.check(cfg, 0, now=t + 5 * MIN)


def test_an_install_that_never_lands_releases_it(cfg, kicks):
    hold, t = _held(cfg)
    hold.check(cfg, 0, now=t)
    update.record(cfg, update.STALE, NEW, now=t + 1)
    assert hold.check(cfg, 0, now=t + 14 * MIN)
    assert not hold.check(cfg, 0, now=t + 15 * MIN)


@pytest.mark.parametrize("answer", [update.FAILED, update.UNKNOWN, update.CURRENT])
def test_an_answer_that_installs_nothing_releases_it_at_once(cfg, kicks, answer):
    hold, t = _held(cfg)
    hold.check(cfg, 0, now=t)
    update.record(cfg, answer, NEW, now=t + 1)
    assert not hold.check(cfg, 0, now=t + 5) and hold.retry_at > t


# --- the daemon --------------------------------------------------------------

class _Client:
    def __init__(self):
        self.claims = 0

    def claim(self, *a, **k):
        self.claims += 1
        return None


def test_a_held_tick_claims_nothing_and_says_so(cfg, kicks, monkeypatch):
    monkeypatch.setattr(main, "_maybe_check_inboxes", lambda *a, **k: None)
    monkeypatch.setattr(main, "_maybe_rearm_watches", lambda *a, **k: None)
    monkeypatch.setattr(readiness, "is_signed_out", lambda cfg: False)
    monkeypatch.setattr(main.refresh, "health", lambda: None)
    monkeypatch.setattr(main, "_shell_health", lambda: None)
    import time
    _busy(cfg, time.time() - 31 * MIN, time.time())
    monkeypatch.setitem(chat_bridge.IN_FLIGHT, "t1", types.SimpleNamespace(turn_id="t1"))
    c = _Client()
    assert main._decide_and_claim(cfg, c, {"paused": False}, True) == "updating"
    assert c.claims == 0
    health = main._laptop_health(cfg)
    assert "newer runner" in health["setting_up"]
    assert "taking no new work" in next(k for k in health["checks"] if k["name"] == "update")["detail"]

    update.HOLD.reset()
    chat_bridge.IN_FLIGHT.clear()
    assert main._decide_and_claim(cfg, c, {"paused": False}, True) == "idle" and c.claims == 1
    assert "setting_up" not in main._laptop_health(cfg)


def test_a_desktop_turn_counts_as_in_flight(cfg, monkeypatch):
    """claude-cli turns run inside this process: an update that did not see them would
    kill them."""
    monkeypatch.setattr(desktop, "in_flight", lambda: ["d1"])
    main._mark_in_flight(cfg)
    assert update.in_flight(cfg) == 1


# --- why there is no expected version -----------------------------------------

class _List:
    def __init__(self, rows=(), boom=None, deployed=""):
        self.rows, self.boom, self.deployed = list(rows), boom, deployed

    def list_runners(self):
        if self.boom:
            raise self.boom
        return self.rows

    def deployed_runner_sha(self):
        return self.deployed


@pytest.mark.parametrize("client,installed,says", [
    (_List(boom=ClientError("GET /runners/ -> timed out", transient=True)), OLD, "could not reach canopy-web"),
    (_List(boom=ClientError("no", transient=False, status=401)), OLD, "refused this runner's token (401)"),
    (_List([]), OLD, "does not list this runner"),
    (_List([{"id": "r-1", "expected_code_sha": ""}]), OLD, "names no runner version"),
    (_List([{"id": "r-1", "expected_code_sha": NEW}]), "", "does not record which version it is"),
])
def test_an_unknown_says_why(cfg, client, installed, says):
    status, expected, why = update.check(cfg, client, installed_sha=installed)
    assert status == update.UNKNOWN and says in why
    update.record(cfg, status, expected, installed=installed, detail=why)
    detail = update.health_check(cfg)["detail"]
    assert says in detail and "expected ?" not in detail


def test_a_known_answer_carries_no_reason(cfg):
    rows = [{"id": "r-1", "expected_code_sha": NEW}]
    assert update.check(cfg, _List(rows), installed_sha=OLD) == (update.STALE, NEW, "")
    assert update.check(cfg, _List(rows), installed_sha=NEW) == (update.CURRENT, NEW, "")
