"""A chat turn the Claude usage limit answered is reported capped, not done.

The runner's half: tell "the limit was the only output" from "the agent did something",
pause first, and report the delivery under an id a re-send repeats. Queueing the message
again is canopy-web's (tests/test_capped_turn_requeue.py).
"""
import json
import types

import pytest

from canopy_runner import chat_bridge, chat_pump, execute
from canopy_runner.cancel import CANCELLED_TURNS
from canopy_runner.chat_bridge import LiveBridge
from canopy_runner.client import ClientError

CAP = "You've hit your weekly limit · resets 9pm (UTC)"


def _cap(text=CAP):
    return {"type": "assistant", "uuid": "u1", "isApiErrorMessage": True, "error": "rate_limit",
            "message": {"model": "<synthetic>", "stop_reason": "stop_sequence",
                        "content": [{"type": "text", "text": text}]}}


def _asst(*blocks, stop="end_turn"):
    return {"type": "assistant", "message": {"stop_reason": stop, "content": list(blocks)}}


def _text(t):
    return {"type": "text", "text": t}


def _user(t="hello"):
    return {"type": "user", "message": {"role": "user", "content": t}}


class _Reader:
    def __init__(self, *batches):
        self.batches = list(batches)

    def read_new(self):
        return self.batches.pop(0) if self.batches else []


class _Client:
    """Records calls in order; `pause` and `finish` each fail as many times as told."""

    def __init__(self, pause_fails=0, finish_errors=()):
        self.calls, self.events, self.finishes = [], [], []
        self.pause_fails, self.finish_errors = pause_fails, list(finish_errors)

    def set_paused(self, runner_id, paused, note="", until=""):
        self.calls.append("pause")
        if self.pause_fails:
            self.pause_fails -= 1
            raise ClientError("pause -> 503", transient=True)
        self.until = until

    def post_events(self, turn_id, evs):
        self.events.extend(evs)

    def finish(self, turn_id, **kw):
        self.calls.append("finish")
        self.finishes.append(kw)
        if self.finish_errors:
            raise self.finish_errors.pop(0)


@pytest.fixture(autouse=True)
def _clean():
    chat_bridge.IN_FLIGHT.clear()
    CANCELLED_TURNS.clear()
    yield
    chat_bridge.IN_FLIGHT.clear()
    CANCELLED_TURNS.clear()


CFG = types.SimpleNamespace(cdp_port=9222, runner_id="r1")


def _bridge(*batches, **kw):
    b = chat_bridge.IN_FLIGHT["t1"] = LiveBridge(turn_id="t1", task="echo-1", reader=_Reader(*batches), **kw)
    return b


def _pump(client, **kw):
    chat_pump.pump_chat_bridges(CFG, client, **kw)


# --- what counts as capped ---------------------------------------------------

def test_the_limit_as_the_only_output_pauses_then_reports_capped():
    c = _Client()
    bridge = _bridge([_user(), _cap()])
    _pump(c)
    assert c.calls == ["pause", "finish"], "canopy-web requeues only while this box is paused"
    assert c.until
    (done,) = c.finishes
    assert done["status"] == "failed" and done["capped_attempt"] == bridge.attempt
    assert done["emdash_task_id"] == "echo-1" and CAP in done["note"]
    assert c.events == [], "the notice is never relayed as the agent's reply"
    assert chat_bridge.IN_FLIGHT == {}


@pytest.mark.parametrize("did", [
    _asst(_text("Let me look."), stop="tool_use"),
    _asst({"type": "tool_use", "id": "x", "name": "Bash", "input": {}}, stop="tool_use"),
    _asst({"type": "thinking", "thinking": "hm"}, stop="tool_use"),
])
def test_an_agent_that_had_started_is_never_reported_capped(did):
    """Any sign of work, words or not: running it again could repeat that work."""
    c = _Client()
    _bridge([_user(), did], [_cap()])
    _pump(c)
    _pump(c)
    (done,) = c.finishes
    assert done["status"] == "done" and not done.get("capped_attempt")
    assert c.events[-1]["payload"]["text"] == CAP, "the sender still sees why it stopped"


def test_an_agent_writing_about_limits_is_a_reply():
    c = _Client()
    _bridge([_user(), _asst(_text(CAP))])
    _pump(c)
    assert c.finishes[0]["status"] == "done" and "pause" not in c.calls


def test_a_notice_for_earlier_work_in_the_session_is_not_this_turns():
    """The reader starts before the message was typed. A notice ahead of its prompt
    answered something else; the message itself may still be taken."""
    b = LiveBridge(turn_id="t1", task="x", reader=None, awaiting_prompt=True)
    b.step([_cap()])
    assert b.done_reason == ""
    b.step([_user(), _asst(_text("Here you go."))])
    assert b.done_reason == "end_turn" and b.pending == ["Here you go."]


def test_a_follow_up_typed_into_the_turn_waits_for_its_own_answer():
    b = LiveBridge(turn_id="t1", task="x", reader=None)
    b.add_rider("t2", "and the other one")
    b.step([_cap()])
    assert b.done_reason == "", "the follow-up has not been received yet"
    b.step([_user("and the other one"), _cap()])
    assert b.done_reason == "capped"

    worked = LiveBridge(turn_id="t1", task="x", reader=None)
    worked.add_rider("t2", "and the other one")
    worked.step([_cap()])
    worked.step([_user("and the other one"), _asst(_text("Done."))])
    assert worked.done_reason == "end_turn" and worked.pending == [CAP, "Done."]


def test_a_notice_still_held_when_the_bridge_gives_up_is_shown():
    b = LiveBridge(turn_id="t1", task="x", reader=None)
    b.add_rider("t2", "never received")
    b.step([_cap()])
    for _ in range(chat_bridge.IDLE_TICKS):
        b.step([])
    assert b.done_reason == "idle" and b.pending == [CAP]


# --- reporting it ------------------------------------------------------------

def test_a_failed_pause_is_retried_before_anything_is_reported():
    c = _Client(pause_fails=2)
    _bridge([_cap()])
    _pump(c)
    _pump(c, fast=True)   # between ticks: not another attempt
    assert c.calls == ["pause"] and "t1" in chat_bridge.IN_FLIGHT
    _pump(c)
    _pump(c)
    assert c.calls == ["pause"] * 3 + ["finish"] and chat_bridge.IN_FLIGHT == {}


def test_a_lost_finish_is_re_sent_as_the_same_attempt():
    c = _Client(finish_errors=[ClientError("finish -> timeout", transient=True)])
    _bridge([_cap()])
    _pump(c)
    _pump(c)
    assert len(c.finishes) == 2
    assert c.finishes[0]["capped_attempt"] == c.finishes[1]["capped_attempt"]
    assert chat_bridge.IN_FLIGHT == {}


def test_a_refused_finish_is_not_re_sent():
    c = _Client(finish_errors=[ClientError("finish -> 404", transient=False, status=404)])
    _bridge([_cap()])
    _pump(c)
    assert len(c.finishes) == 1 and chat_bridge.IN_FLIGHT == {}


def test_a_pause_that_never_lands_ends_in_a_report_not_a_wedge():
    c = _Client(pause_fails=10_000)
    _bridge([_cap()])
    for _ in range(chat_pump.CAPPED_MAX_ATTEMPTS):
        _pump(c)
    assert len(c.finishes) == 1 and chat_bridge.IN_FLIGHT == {}


def test_a_stop_pressed_meanwhile_wins(monkeypatch):
    c = _Client(pause_fails=1)
    _bridge([_cap()])
    _pump(c)
    CANCELLED_TURNS.add("t1")
    monkeypatch.setattr("canopy_runner.cdp_control.interrupt", lambda *a, **k: {"action": "idle"})
    _pump(c)
    assert c.finishes[-1]["status"] == "cancelled" and not c.finishes[-1].get("capped_attempt")


def test_the_message_may_be_typed_again_when_it_comes_back():
    """`_TYPED_TURNS`/`_CREATED_TURNS` refuse a turn this box delivered once. Nothing was
    done with this one, so its return is not a repeat."""
    for tid in ("t1", "t2", "other"):
        execute._TYPED_TURNS[tid] = 1.0
        execute._note_created(tid, "echo-1")
    b = _bridge([_cap()])
    b.riders.append(chat_bridge.Rider(turn_id="t2", probe="x", received=True))
    _pump(_Client())
    assert set(execute._TYPED_TURNS) == set(execute._CREATED_TURNS) == {"other"}


def test_each_delivery_has_its_own_attempt():
    """Transcript batches are numbered per delivery; a second one reusing the first's ids
    would have its first batch dropped as a repeat."""
    a, b = (LiveBridge(turn_id="t1", task="x", reader=None) for _ in range(2))
    assert a.attempt and a.attempt != b.attempt


def test_a_new_session_that_was_capped_before_the_bridge_started(monkeypatch, tmp_path):
    """A capped login answers within a second of the session's create: the notice is
    already in the transcript when the bridge attaches."""
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(json.dumps(_user()) + "\n" + json.dumps(_cap()) + "\n")
    monkeypatch.setattr(execute.cdp_control, "create_task", lambda *a, **k: {"task": "echo-1"})
    monkeypatch.setattr(execute, "_wait_for_transcript", lambda *a, **k: transcript)
    c = _Client()
    c.resolve_session = lambda *a, **k: {"reuse": False}
    c.start = c.record_session = c.post_transcript = lambda *a, **k: None
    execute.execute_chat_turn(types.SimpleNamespace(cdp_port=9222, emdash_db="/nonexistent"), c, "r1", {
        "id": "t1", "agent_slug": "echo", "project": "", "workspace_slug": "w", "prompt": "hello",
        "origin_ref": {"chat_session_id": "s1", "thread_key": "s1"}})
    _pump(c)
    assert c.finishes[0]["capped_attempt"]
