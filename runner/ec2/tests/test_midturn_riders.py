"""A message sent to a conversation whose turn this box is running reaches that turn.

canopy-web claims it to this box as a RIDER (`rides_turn_id`) only when the box
reports `midturn` on its heartbeat (`routing_orders.may_ride`). The box delivers it
through the ACP adapter's steering request, so the model reads it at its next step
instead of after the turn ends. A rider it cannot deliver is finished `failed`
before anything reached the session, which canopy-web reads as "queue it again
behind the running turn" (`services.finish_turn`, MIDTURN_FAILED): late, never lost.
"""
from __future__ import annotations

import threading
import time

import pytest

HOST = "11111111-2222-3333-4444-555555555555"
RIDER = "99999999-8888-7777-6666-555555555555"


class _Pending:
    def __init__(self, value=None, error=None):
        self._value, self._error = value, error

    def result(self, timeout=None):
        if self._error is not None:
            raise RuntimeError(self._error)
        return self._value


class _Agent:
    """The part of `canopy_acp.AcpAgent` a rider touches."""

    def __init__(self, outcome="injected", error=None, steering=True):
        self.session_id = "acp-session-1"
        self.init_result = {"_meta": {"steering": {"supported": steering}}}
        self.supports_steering = steering
        self.steered: list[str] = []
        self._outcome, self._error = outcome, error

    def steer(self, text):
        self.steered.append(text)
        return _Pending({"outcome": self._outcome} if self._outcome else {}, self._error)


@pytest.fixture
def box(cloud_runner, monkeypatch):
    calls: list[tuple] = []

    def api(method, path, body=None, **_kw):
        calls.append((method, path, body))
        return 200, {}

    monkeypatch.setattr(cloud_runner, "_api", api)
    monkeypatch.setattr(cloud_runner, "RUNNER_EXECUTOR", "acp")
    cloud_runner.calls = calls
    yield cloud_runner
    cloud_runner._acp_unregister(HOST)


def _rider(**extra):
    return {"id": RIDER, "rides_turn_id": HOST, "prompt": "Stop: the plan changed.",
            "initiator": {"kind": "user", "user": {"id": 7, "name": "Jo Ann",
                                                   "email": "jo@example.org"}}, **extra}


def _finishes(box):
    return [body for method, path, body in box.calls if path == f"/turns/{RIDER}/finish"]


def test_a_rider_is_steered_into_the_running_turn_and_started(box):
    agent = _Agent()
    box._acp_register(HOST, agent)
    box._announce_session(HOST, "acp-session-1")

    assert box.deliver_rider(_rider(claimed_at="2026-01-02T03:04:05.678901Z")) is True

    assert len(agent.steered) == 1
    assert "Stop: the plan changed." in agent.steered[0]
    # The running turn's envelope is its own asker's: the sender is named.
    assert "Jo Ann <jo@example.org>" in agent.steered[0]
    assert ("POST", f"/turns/{RIDER}/start", {
        "session_id": "acp-session-1", "claimed_at": "2026-01-02T03:04:05.678901Z"}) in box.calls
    events = [b for m, p, b in box.calls if p == f"/turns/{RIDER}/events"]
    assert events[0]["events"][0]["payload"] == {"status": "delivered_midturn", "rides_turn": HOST}
    # Never finished here: canopy-web closes it with the turn it rode.
    assert _finishes(box) == []


@pytest.mark.parametrize("agent, why", [
    (None, "not running on this box"),
    (_Agent(outcome="promptRequired"), "had just ended"),
    (_Agent(error="Method not found"), "did not take it"),
])
def test_a_rider_that_cannot_ride_is_handed_back_for_after_the_turn(box, agent, why, monkeypatch):
    """Finished failed with no session started, so canopy-web queues it again behind
    the running turn rather than ending the person's message failed."""
    from canopy_acp import rider

    monkeypatch.setattr(rider, "PROMPT_GRACE_SECONDS", 0)
    if agent is not None:
        box._acp_register(HOST, agent)

    assert box.deliver_rider(_rider()) is False

    (finish,) = _finishes(box)
    assert finish["status"] == "failed"
    assert why in finish["result_note"]
    assert not [p for _m, p, _b in box.calls if p.endswith("/start")]


@pytest.fixture
def starting(box, monkeypatch):
    """HOST is on this box and still being set up; `sleep` runs what happens meanwhile."""
    monkeypatch.setitem(box._IN_FLIGHT, HOST, None)
    steps: list = []
    monkeypatch.setattr(box.time, "sleep", lambda _s: steps.pop(0)() if steps else
                        pytest.fail("waited with nothing left to happen"))
    yield steps
    box._clear_stop(HOST)


def test_a_rider_waits_for_a_turn_that_is_still_starting(box, starting):
    """A moved chat's hand-over turn takes a minute to set up, and the message that woke
    the chat is claimed a second after it."""
    agent = _Agent()
    starting += [lambda: None, lambda: box._acp_register(HOST, agent),
                 lambda: box._announce_session(HOST, "acp-session-1")]

    assert box.deliver_rider(_rider()) is True

    assert len(agent.steered) == 1 and _finishes(box) == []


def test_a_rider_there_before_the_prompt_is_offered_again(box, starting):
    agent = _Agent(outcome="promptRequired")

    def session():
        box._acp_register(HOST, agent)
        box._announce_session(HOST, "acp-session-1")

    starting += [session, lambda: setattr(agent, "_outcome", "injected")]
    assert box.deliver_rider(_rider()) is True
    assert len(agent.steered) == 2


def test_a_rider_whose_turn_never_starts_is_handed_back(box, starting):
    starting += [lambda: box._IN_FLIGHT.pop(HOST)]
    assert box.deliver_rider(_rider()) is False
    assert _finishes(box)[0]["status"] == "failed"


def test_a_rider_claimed_just_before_the_prompt_goes_in_is_offered_again(box, starting):
    """The session is announced, then reported to canopy-web, then prompted: a rider that
    arrives in between waited for nothing, and the turn has not ended either."""
    agent = _Agent(outcome="promptRequired")
    box._acp_register(HOST, agent)
    box._announce_session(HOST, "acp-session-1")
    starting += [lambda: setattr(agent, "_outcome", "injected")]
    assert box.deliver_rider(_rider()) is True


def test_a_rider_never_joins_a_later_run_of_the_turn_it_waited_for(box, starting):
    """A turn that failed to start is queued again under its own id, and this message with it.
    Claimed again, both are back here: put in by this wait too, it would be answered twice."""
    later = _Agent()
    box._STARTED_AT[HOST] = 1.0

    def run_again():
        box._STARTED_AT[HOST] = 2.0
        box._acp_register(HOST, later)
        box._announce_session(HOST, "acp-session-2")

    starting += [run_again]
    try:
        assert box.deliver_rider(_rider(claimed_at="first")) is False
    finally:
        box._STARTED_AT.pop(HOST, None)
    assert later.steered == []
    # Named by its claim, so canopy-web leaves the message's next claim alone.
    assert _finishes(box)[0]["claimed_at"] == "first"


def test_messages_that_waited_go_in_in_the_order_they_were_claimed(box, monkeypatch):
    """Each is delivered on its own thread, and all wake at the same moment."""
    from canopy_acp import rider

    monkeypatch.setattr(rider, "POLL_SECONDS", 0.01)
    agent = _Agent()
    monkeypatch.setitem(box._IN_FLIGHT, HOST, None)
    first_waits = threading.Event()
    real = box._in_flight_ids

    def in_flight():   # the first claimed is the last to look
        if threading.current_thread().name == "one":
            first_waits.set()
            time.sleep(0.05)
        return real()

    monkeypatch.setattr(box, "_in_flight_ids", in_flight)
    one = threading.Thread(target=box.deliver_rider, args=(_rider(prompt="one"),), name="one")
    two = threading.Thread(target=box.deliver_rider, args=(_rider(id="two", prompt="two"),), name="two")
    one.start()
    assert first_waits.wait(2)
    two.start()
    time.sleep(0.02)
    box._acp_register(HOST, agent)
    box._announce_session(HOST, "acp-session-1")
    one.join(5), two.join(5)
    box._clear_stop(HOST)
    assert [text.rsplit("\n", 1)[-1] for text in agent.steered] == ["one", "two"]


def test_a_rider_with_attachments_does_not_wait_for_the_start(box, starting):
    assert box.deliver_rider(_rider(origin_ref={"attachments": [{"id": 3}]})) is False


def test_a_start_canopy_did_not_take_is_reported_again(box, monkeypatch):
    """Never started, it would be queued again and answered twice."""
    monkeypatch.setattr(box.time, "sleep", lambda _s: None)
    box._acp_register(HOST, _Agent())
    answers, starts = [(503, None)] * 9 + [(200, {})], []   # as long as canopy-web is away

    def api(method, path, body=None, **_kw):
        if path.endswith("/start"):
            starts.append(path)
            return answers.pop(0)
        return 200, {}

    monkeypatch.setattr(box, "_api", api)
    assert box.deliver_rider(_rider()) is True
    assert len(starts) == 10


def test_a_rider_with_attachments_waits_for_a_turn_of_its_own(box):
    agent = _Agent()
    box._acp_register(HOST, agent)

    assert box.deliver_rider(_rider(origin_ref={"attachments": [{"id": 3}]})) is False

    assert agent.steered == []
    assert "attachments" in _finishes(box)[0]["result_note"]


def test_a_claimed_rider_takes_no_turn_slot(box, monkeypatch):
    """A rider is delivered on its own thread, never `_start_turn`'s worker: it runs
    no CLI, so it must not count against MAX_CONCURRENT_TURNS or build a turn."""
    delivered = threading.Event()
    monkeypatch.setattr(box, "deliver_rider", lambda turn: delivered.set())
    monkeypatch.setattr(box, "_start_turn", lambda *a: pytest.fail("a rider must not start a turn"))

    assert box._take_rider(_rider()) is True
    assert delivered.wait(2)
    assert box._take_rider({"id": "t", "prompt": "x"}) is False


def test_the_ws_claim_hands_a_rider_over_before_any_turn_is_built(box, monkeypatch):
    monkeypatch.setattr(box, "claim_gate", lambda: (True, "", ""))
    monkeypatch.setattr(box, "backed_off_slugs", lambda: [])
    monkeypatch.setattr(box, "_ws_request", lambda ws, frame, kind, **kw: {"turn": _rider()})
    taken = []
    monkeypatch.setattr(box, "_take_rider", lambda turn: taken.append(turn["id"]) or True)
    monkeypatch.setattr(box, "_session_resume_plan",
                        lambda *a: pytest.fail("a rider resumes nothing"))

    assert box._claim_and_run_once(object(), "runner-1") is True
    assert taken == [RIDER]


def test_midturn_is_reported_only_by_an_acp_box_whose_adapter_steers(box, monkeypatch):
    """canopy-web hands a rider only to a box reporting it: a box that could not
    deliver one would run it as a second turn beside the first."""
    monkeypatch.setattr(box, "_ACP_STEERING", None)
    assert box._heartbeat_body([])["midturn"] == 0  # no adapter has started yet

    box._acp_register(HOST, _Agent(steering=True))
    assert box._heartbeat_body([])["midturn"] == box.MIDTURN_VERSION

    monkeypatch.setattr(box, "RUNNER_EXECUTOR", "cli")
    assert box._heartbeat_body([])["midturn"] == 0  # `claude -p` reads no input once started

    monkeypatch.setattr(box, "RUNNER_EXECUTOR", "acp")
    monkeypatch.setattr(box, "SENSITIVE_DATA_MODE", True)
    assert box._heartbeat_body([])["midturn"] == 0

    monkeypatch.setattr(box, "SENSITIVE_DATA_MODE", False)
    box._acp_register(HOST, _Agent(steering=False))
    assert box._heartbeat_body([])["midturn"] == 0


def test_an_adapter_attached_after_a_restart_does_not_change_what_the_box_reports(box, monkeypatch):
    monkeypatch.setattr(box, "_ACP_STEERING", True)
    attached = _Agent()
    attached.init_result = {}  # its `initialize` was the previous daemon's

    box._acp_register(HOST, attached)

    assert box._ACP_STEERING is True


class _OldConn:
    def __init__(self):
        self.sent = []

    def request(self, method, params):
        self.sent.append((method, params))
        return _Pending({"outcome": "injected"})


class _OldAgent:
    """An AcpAgent from a canopy_acp older than steering: no `steer`, no
    `init_result`. A new daemon imports canopy_acp for the turns it adopts before
    its bootstrap moves the clone to the deployed sha, so it runs this one until its
    next restart."""

    def __init__(self, init):
        self.session_id = "acp-session-1"
        self.conn = _OldConn()
        self._init = init

    def start(self):
        return self._init


def test_an_older_canopy_acp_still_reports_and_delivers(box, monkeypatch):
    monkeypatch.setattr(box, "_ACP_STEERING", None)
    agent = box._keeping_initialize(_OldAgent({"_meta": {"steering": {"supported": True}}}))
    agent.start()
    box._acp_register(HOST, agent)
    assert box._heartbeat_body([])["midturn"] == box.MIDTURN_VERSION

    assert box.deliver_rider(_rider()) is True

    ((method, params),) = agent.conn.sent
    assert method == "_session/steering"
    assert params["sessionId"] == "acp-session-1"
    assert params["_meta"] == {"steering": {"idleBehavior": "promptRequired"}}
    assert "Stop: the plan changed." in params["prompt"][0]["text"]


def test_an_older_adapter_that_does_not_steer_keeps_the_box_off(box, monkeypatch):
    monkeypatch.setattr(box, "_ACP_STEERING", None)
    agent = box._keeping_initialize(_OldAgent({"protocolVersion": 1}))
    agent.start()
    box._acp_register(HOST, agent)
    assert box._heartbeat_body([])["midturn"] == 0


@pytest.mark.parametrize(("reason", "running", "asks"), [
    ("turn_cap", True, True), ("memory", True, True), ("disk", True, True),
    ("turn_cap", False, False),                             # nothing here to ride
    ("setup", True, False), ("token_refused", True, False)])
def test_a_full_box_still_takes_messages_for_the_turns_it_runs(box, monkeypatch, reason, running, asks):
    monkeypatch.setattr(box, "claim_gate", lambda: (False, reason, ""))
    monkeypatch.setattr(box, "backed_off_slugs", lambda: ["hal"])
    monkeypatch.setattr(box, "_ACP_STEERING", True)
    monkeypatch.setattr(box, "_in_flight_ids", lambda: [HOST] if running else [])
    monkeypatch.setattr(box, "_api", lambda m, path, *a, **kw: box.calls.append((m, path)) or (200, _rider()))
    monkeypatch.setattr(box, "_ws_request", lambda *a, **kw: pytest.fail("an ordinary claim"))
    taken = []
    monkeypatch.setattr(box, "_take_rider", lambda turn: taken.append(turn["id"]) or True)

    assert box._claim_and_run_once(None, "r1") is asks
    assert box.calls == ([("POST", "/runners/r1/claim-riders?paused=hal")] if asks else [])
    assert taken == ([RIDER] if asks else [])


def test_a_canopy_web_without_the_riders_route_leaves_the_message_queued(box, monkeypatch):
    monkeypatch.setattr(box, "_ACP_STEERING", True)
    monkeypatch.setattr(box, "backed_off_slugs", lambda: [])
    monkeypatch.setattr(box, "_in_flight_ids", lambda: [HOST])
    monkeypatch.setattr(box, "_api", lambda *a, **kw: (404, {"title": "Not Found"}))
    assert box._claim_rider("r1", "turn_cap") is False
