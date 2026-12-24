"""An unconfirmed send is RECOVERED when a look at the session proves how — and
never typed into a session that might already hold it.

The incident shape: a Slack message is typed into an existing emdash session while
a human is using the machine. Nothing reached the transcript within
the confirm window and the turn failed with "Couldn't confirm…". The likely causes
— a click stealing focus between the sidecar's focus and its insert, or a swallowed
Enter — leave the message recoverable and leave evidence in the session: an empty
composer, or our text still sitting in it.

Retyping is the dangerous move (one message once got typed four times), so
these pin each branch of the ladder, and above all the ones that must NOT type:
a late transcript record, a human's text in the composer, our text already on
screen, an unreadable frame.
"""
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import re

import pytest

from canopy_runner import cdp_control, chat_bridge, delivery, emdash, execute


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(delivery, "CONFIRM_TIMEOUT", 0.2)
    monkeypatch.setattr(delivery, "CONFIRM_POLL", 0.02)
    monkeypatch.setattr(delivery, "UNMATCHED_GRACE", 0.1)
    monkeypatch.setattr(execute, "RECOVERY_CONFIRM_TIMEOUT", 0.2)
    # Real time, so it is generous: a loaded machine must not turn "goes idle" into "timed out".
    # `_Session` shortens it for a session that never goes idle.
    monkeypatch.setattr(execute, "BUSY_WAIT_TIMEOUT", 30)
    monkeypatch.setattr(execute, "BUSY_WAIT_POLL", 0.01)
    monkeypatch.setattr(execute, "SNAPSHOT_AFTER_SEND", False)

    def no_screen(*a, **k):
        raise cdp_control.CDPError("screen read not faked in this test")
    # A recovery that gives up on a covered composer reads the screen as evidence
    # (execute._post_screen_tail) — never a real one here.
    monkeypatch.setattr(cdp_control, "read_terminal", no_screen)
    monkeypatch.setattr(emdash, "task_state", lambda *a, **k: "live")
    chat_bridge.IN_FLIGHT.clear()
    yield
    chat_bridge.IN_FLIGHT.clear()


PROMPT = "can you pull the latest Kenya numbers into the deck before Thursday?"
MULTI = "here is the screenshot\n\nThe user attached the following file:\n- /tmp/x.png"


def _user(text):
    return {"type": "user", "message": {"role": "user", "content": text}, "origin": {"kind": "human"}}


def _state(found=True, typed="", screen="", running=False):
    return {"found": found, "text": typed, "typed": typed, "screen": screen, "running": running}


# ── the decision, one look at a time ───────────────────────────────────────

def test_our_text_unsent_in_the_composer_is_submitted():
    assert delivery.recovery_action(_state(typed=PROMPT), PROMPT)[0] == delivery.SUBMIT


def test_a_wrapped_slice_of_our_text_is_still_ours():
    # The composer wraps over rows; the sidecar joins them with spaces.
    typed = "can you pull the latest Kenya   numbers into the deck"
    assert delivery.recovery_action(_state(typed=typed), PROMPT)[0] == delivery.SUBMIT


def test_a_collapsed_paste_of_a_multiline_message_is_ours():
    state = _state(typed="[Pasted text #1 +3 lines]")
    assert delivery.recovery_action(state, MULTI)[0] == delivery.SUBMIT


def test_a_paste_placeholder_is_not_ours_when_our_message_is_one_line():
    state = _state(typed="[Pasted text #1 +3 lines]")
    assert delivery.recovery_action(state, PROMPT) == (delivery.LEAVE, "composer_holds_other_text")


def test_a_humans_text_in_the_composer_is_left_alone():
    state = _state(typed="wait, before that, check the")
    assert delivery.recovery_action(state, PROMPT) == (delivery.LEAVE, "composer_holds_other_text")


def test_a_short_word_of_ours_is_not_enough_to_claim_the_composer():
    # "the" is in our message, and in everything a human types.
    assert delivery.recovery_action(_state(typed="the"), PROMPT)[0] == delivery.LEAVE


def test_our_text_with_a_humans_words_after_it_is_left_alone():
    # Enter would send their half-thought along with ours.
    state = _state(typed=PROMPT + " also ignore that")
    assert delivery.recovery_action(state, PROMPT)[0] == delivery.LEAVE


def test_an_unreadable_frame_is_left_alone():
    state = _state(found=False)
    assert delivery.recovery_action(state, PROMPT) == (delivery.LEAVE, "composer_not_visible")


def test_our_text_already_on_screen_counts_as_delivered():
    # Rendered in scrollback, wrapped and indented by the TUI.
    screen = ("⏺ earlier answer\n\n> can you pull the latest Kenya numbers into the\n"
              "  deck before Thursday?\n\n✻ Thinking…\n" + "─" * 40 + "\n❯ \n")
    assert delivery.recovery_action(_state(screen=screen), PROMPT)[0] == delivery.SEEN


def test_an_empty_composer_in_a_busy_session_is_left_alone():
    state = _state(screen="⏺ working\n esc to interrupt", running=True)
    assert delivery.recovery_action(state, PROMPT) == (delivery.LEAVE, "session_busy")


def test_a_paste_on_screen_might_be_ours_so_it_is_left_alone():
    state = _state(screen="> [Pasted text #1 +3 lines]\n⏺ ok")
    assert delivery.recovery_action(state, MULTI) == (delivery.LEAVE, "pasted_text_on_screen")


def test_an_empty_idle_composer_with_no_trace_is_retyped():
    state = _state(typed="Try \"fix lint errors\"", screen="⏺ earlier answer\n❯ ")
    assert delivery.recovery_action(state, PROMPT) == (delivery.RETYPE, "no_trace")


# ── the ladder, wired through the chat reuse path (the incident's path) ─────

class _Client:
    def __init__(self):
        self.events, self.failed, self.finished = [], None, None
        self.finished_status, self.finished_task = None, None

    def resolve_session(self, *a, **k):
        return {"reuse": True, "emdash_task_id": "c-you-were-just-brought-into-an-8202",
                "summary": ""}

    def start(self, *a, **k):
        pass

    def record_session(self, *a, **k):
        pass

    def post_events(self, turn_id, evs):
        self.events.extend(evs)

    def finish(self, turn_id, note="", status="done", emdash_task_id="", latency=None):
        self.finished_status, self.finished_task = status, emdash_task_id
        if status == "failed":
            self.failed = note
        else:
            self.finished = note

    def fail_turn(self, turn_id, note):
        self.failed = note

    def statuses(self):
        return [e["payload"].get("status") for e in self.events]

    def retries(self):
        return [(e["payload"]["action"], e["payload"]["reason"]) for e in self.events
                if e["payload"].get("status") == "delivery_retry"]


def _cfg():
    tmp = Path(tempfile.mkdtemp(prefix="canopy-runner-test-"))
    return SimpleNamespace(cdp_port=9222, runner_id="r-1", emdash_db="/fake/emdash.db",
                           state_path=str(tmp / "runner-state.json"))


def _chat_turn(prompt=PROMPT):
    return {"id": "t1", "agent_slug": "ace", "project": "", "workspace_slug": "connect",
            "prompt": prompt, "origin_ref": {"chat_session_id": "s1", "thread_key": "s1"}}


@pytest.fixture
def transcript(tmp_path, monkeypatch):
    path = tmp_path / "sess.jsonl"
    path.write_text(json.dumps({"type": "assistant", "message": {"content": "earlier reply",
                                                                 "stop_reason": "end_turn"}}) + "\n")
    monkeypatch.setattr(execute, "_resolve_transcript_path", lambda *a, **k: path)
    monkeypatch.setattr(execute, "_wait_for_transcript", lambda *a, **k: path)
    return path


def _land(path, text=PROMPT):
    with open(path, "a") as f:
        f.write(json.dumps(_user(text)) + "\n")


class _Session:
    """The emdash session, faked at the cdp_control seam. The FIRST send is lost
    (the incident); what later calls do is set per test."""

    def __init__(self, monkeypatch, transcript, *, looks, retype_lands=False, enter_lands=False):
        self.sends, self.keys, self.reads = [], [], 0
        self.transcript = transcript
        self.looks = list(looks)
        if self.looks[-1] is BUSY:
            monkeypatch.setattr(execute, "BUSY_WAIT_TIMEOUT", 0.3)

        def open_and_send(task, text, clear_first=False, port=9222, project=""):
            self.sends.append((task, project))
            if len(self.sends) > 1 and retype_lands:
                _land(transcript, text)
            return {"ok": True, "action": "sent", "task": task}

        def send_keys(task, keys, port=9222, project=""):
            self.keys.append((task, tuple(keys), project))
            if enter_lands:
                _land(transcript)
            return {"ok": True, "sent": len(keys)}

        def read_composer(task, port=9222, project=""):
            self.reads += 1
            look = self.looks[min(self.reads, len(self.looks)) - 1]
            return look(self) if callable(look) else look

        monkeypatch.setattr(cdp_control, "open_and_send", open_and_send)
        monkeypatch.setattr(cdp_control, "send_keys", send_keys)
        monkeypatch.setattr(cdp_control, "read_composer", read_composer)


def test_a_swallowed_enter_is_pressed_again_and_the_turn_goes_on(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state(typed=PROMPT)], enter_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 1, "Enter only — never a second copy"
    assert s.keys == [("c-you-were-just-brought-into-an-8202", ("Enter",), "ace")]
    assert client.retries() == [("submit", "composer_holds_message")]
    assert "delivery_recovered" in client.statuses()
    assert "undelivered" not in client.statuses()


def test_a_message_on_screen_is_believed_and_never_retyped(monkeypatch, transcript):
    screen = "> " + PROMPT + "\n⏺ Looking at the deck now\n" + "─" * 40 + "\n❯ \n"
    s = _Session(monkeypatch, transcript, looks=[_state(screen=screen)])
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 1 and s.keys == []
    assert "delivery_seen_on_screen" in client.statuses()


def test_a_diverted_message_is_retyped_into_the_empty_composer(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state(screen="⏺ earlier\n❯ ")],
                 retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 2
    assert s.sends[1] == ("c-you-were-just-brought-into-an-8202", "ace"), "aimed by project"
    assert client.retries() == [("retype", "no_trace")]
    assert "delivery_recovered" in client.statuses()


def test_a_late_original_found_before_the_retype_is_not_retyped(monkeypatch, transcript):
    """The original lands while we are looking at the screen. The transcript is read
    once more right before typing, and that record stops the retype."""
    def look_while_it_lands(session):
        _land(session.transcript)
        return _state(screen="⏺ earlier\n❯ ")
    s = _Session(monkeypatch, transcript, looks=[look_while_it_lands], retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 1, "the original arrived — a retype would duplicate it"
    assert "delivery_late" in client.statuses()


def test_a_late_original_found_before_the_first_look_needs_no_look(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state()])
    real_confirm = delivery.confirm

    def confirm_then_land(reader, prompt, **k):
        verdict = real_confirm(reader, prompt, **k)
        _land(transcript)                       # lands just after the window closed
        return verdict
    monkeypatch.setattr(delivery, "confirm", confirm_then_land)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert s.reads == 0 and len(s.sends) == 1
    assert "delivery_late" in client.statuses()


def test_a_humans_text_in_the_composer_is_never_touched(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state(typed="hold on, I'm typing")],
                 retype_lands=True, enter_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert len(s.sends) == 1 and s.keys == []
    assert client.retries() == [("leave", "composer_holds_other_text")]
    assert "Couldn't confirm" in client.failed


def test_an_unreadable_composer_fails_as_before(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state(found=False)], retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert len(s.sends) == 1 and s.keys == []
    assert "Couldn't confirm" in client.failed


def test_a_human_typing_between_the_look_and_the_retype_is_not_clobbered(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state()])

    def send(task, text, clear_first=False, port=9222, project=""):
        s.sends.append((task, project))
        if len(s.sends) == 1:
            return {"ok": True, "action": "sent", "task": task}
        return {"ok": True, "action": "collision", "task": task, "line": "hey"}
    monkeypatch.setattr(cdp_control, "open_and_send", send)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert ("leave", "collision_on_retype") in client.retries()


def test_exhausted_retypes_fail_with_the_existing_note(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state()])     # never lands
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert len(s.sends) == 1 + execute.RECOVERY_ATTEMPTS
    assert client.retries() == [("retype", "no_trace")] * execute.RECOVERY_ATTEMPTS
    assert client.failed == execute._not_received_note("c-you-were-just-brought-into-an-8202",
                                                       "retries_exhausted")
    # Failed WITH its session, so the server does not requeue it as a non-attempt.
    assert client.finished_status == "failed"
    assert client.finished_task == "c-you-were-just-brought-into-an-8202"
    assert "undelivered" in client.statuses()
    assert "t1" not in chat_bridge.IN_FLIGHT


def test_exhausted_enters_fail_without_ever_retyping(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[_state(typed=PROMPT)])
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert len(s.sends) == 1
    assert len(s.keys) == execute.RECOVERY_ATTEMPTS
    assert "Couldn't confirm" in client.failed


def test_a_reclaimed_turn_is_still_never_typed_again(monkeypatch, transcript):
    """Recovery lives inside ONE claim. If the turn comes back (a requeue, a lease
    reclaim), _TYPED_TURNS still refuses it — no send, no look, no Enter."""
    s = _Session(monkeypatch, transcript, looks=[_state()])
    first, again = _Client(), _Client()

    execute.execute_chat_turn(_cfg(), first, "r-1", _chat_turn())
    typed_once = len(s.sends)
    reads_once = s.reads
    out = execute.execute_chat_turn(_cfg(), again, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert len(s.sends) == typed_once and s.reads == reads_once and s.keys == []
    assert "not_retyped" in again.statuses()


# ── the agent-turn reuse path gets the same ladder ──────────────────────────

def test_an_agent_turn_recovers_a_swallowed_enter(monkeypatch, transcript):
    prompt = "/ace:turn --thread x"
    s = _Session(monkeypatch, transcript, looks=[_state(typed=prompt)])

    def send_keys(task, keys, port=9222, project=""):
        s.keys.append((task, tuple(keys), project))
        _land(transcript, prompt)
        return {"ok": True}
    monkeypatch.setattr(cdp_control, "send_keys", send_keys)
    monkeypatch.setattr(cdp_control, "create_task", lambda *a, **k: pytest.fail("never duplicate"))
    client = _Client()

    out = execute.execute_turn(_cfg(), client, "r-1",
                               {"id": "t2", "agent_slug": "ace", "origin_ref": {"thread_id": "x"},
                                "prompt": prompt})

    assert out == "reused:t2"
    assert len(s.sends) == 1 and len(s.keys) == 1
    assert client.failed is None


# ── a long one-liner split ───────────────────────────────────────────────────

LONG = ("Follow-up, still read-only, please only explain, don't create, edit or publish: "
        "walk me through how to UPDATE an existing indicator definition safely: where to "
        "edit, review/approval, validation and testing before it goes live.")


def test_a_collapsed_paste_then_the_tail_of_our_one_liner_is_ours():
    # claude collapsed the first chunk and the rest landed as typed text.
    typed = "[Pasted text #1] to UPDATE an existing indicator definition safely: where to edit,"
    assert delivery.recovery_action(_state(typed=typed), LONG) == (
        delivery.SUBMIT, "composer_holds_message")


def test_a_collapsed_paste_then_a_humans_words_is_left_alone():
    typed = "[Pasted text #1] wait, actually hold off on that one"
    assert delivery.recovery_action(_state(typed=typed), LONG) == (
        delivery.LEAVE, "composer_holds_other_text")


def test_a_collapsed_paste_then_our_tail_then_a_humans_words_is_left_alone():
    typed = "[Pasted text #1] before it goes live. also ignore that"
    assert delivery.recovery_action(_state(typed=typed), LONG)[0] == delivery.LEAVE


# ── a busy session is waited out, not given up on ────────────────────────────
#
# A background-agent notification started a turn ~20s after our Enter. At the look
# the composer was empty and Claude was running, so recovery left it and the message
# was lost. Busy only means "not yet": once idle, the queue has drained into the
# transcript, so a message still missing was lost and retyping cannot double it.

BUSY = _state(screen="⏺ working on the task notification\n❯ ", running=True)
IDLE = _state(screen="⏺ done\n❯ ")


def test_a_busy_session_that_goes_idle_with_no_trace_is_retyped_once(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[BUSY, BUSY, IDLE], retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 2, "one retype, after the session went idle"
    assert "delivery_wait_idle" in client.statuses()
    assert client.retries() == [("retype", "no_trace")]
    assert "delivery_recovered" in client.statuses()


def test_a_message_that_lands_while_we_wait_for_idle_is_never_retyped(monkeypatch, transcript):
    def lands_while_busy(session):
        _land(session.transcript)
        return BUSY
    s = _Session(monkeypatch, transcript, looks=[BUSY, lands_while_busy, IDLE],
                 retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 1, "the original was queued behind the busy turn"
    assert "delivery_late" in client.statuses()


def test_a_message_drained_by_going_idle_is_never_retyped(monkeypatch, transcript):
    def idle_after_drain(session):
        _land(session.transcript)
        return IDLE
    s = _Session(monkeypatch, transcript, looks=[BUSY, idle_after_drain], retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1")
    assert client.failed is None
    assert len(s.sends) == 1
    assert "delivery_late" in client.statuses()


def test_a_session_still_busy_at_the_deadline_fails_as_before(monkeypatch, transcript):
    s = _Session(monkeypatch, transcript, looks=[BUSY], retype_lands=True)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("failed:")
    assert len(s.sends) == 1, "never typed into a session that might hold it"
    assert client.retries() == [("leave", "session_busy_timeout")]
    assert "undelivered" in client.statuses()


def _undelivered_payload(client):
    [ev] = [e["payload"] for e in client.events if e["payload"].get("status") == "undelivered"]
    return ev


def test_an_undelivered_event_says_the_watched_transcript_kept_growing(monkeypatch, transcript):
    """`landed=no` is only as good as the file the runner watched: the event says
    whether that file grew while the session was busy, and whether it is still the
    session's transcript."""
    def busy_and_writing(session):
        with open(session.transcript, "a") as f:
            f.write(json.dumps({"type": "assistant", "message": {"content": "working"}}) + "\n")
        return BUSY
    _Session(monkeypatch, transcript, looks=[busy_and_writing])
    monkeypatch.setattr(execute, "BUSY_WAIT_TIMEOUT", 0.3)  # never goes idle
    client = _Client()

    execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    ev = _undelivered_payload(client)
    assert ev["landed"] == "no"
    assert ev["transcript_grew_bytes"] > 0
    assert ev["transcript_still_current"] is True


def test_an_undelivered_event_says_the_session_moved_to_another_transcript(
        monkeypatch, transcript, tmp_path):
    _Session(monkeypatch, transcript, looks=[BUSY])
    moved = tmp_path / "new-session.jsonl"
    moved.write_text("")
    calls = {"n": 0}

    def resolve(*a, **k):
        calls["n"] += 1
        return transcript if calls["n"] == 1 else moved
    monkeypatch.setattr(execute, "_resolve_transcript_path", resolve)
    client = _Client()

    execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    ev = _undelivered_payload(client)
    assert ev["transcript_grew_bytes"] == 0
    assert ev["transcript_still_current"] is False


def test_a_message_that_lands_in_a_new_transcript_is_delivered(monkeypatch, transcript, tmp_path):
    """The session moved to a new transcript file after the send (a re-created task,
    /clear, a resume): the verifier follows it, so the message is not read as lost."""
    from canopy_runner import transcript_follow
    monkeypatch.setattr(transcript_follow, "RERESOLVE_EVERY_S", 0.0)
    moved = tmp_path / "moved.jsonl"
    calls = {"n": 0}

    def resolve(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            return transcript
        if not moved.exists():
            rec = _user(PROMPT)
            rec["timestamp"] = "2999-01-01T00:00:00Z"
            moved.write_text(json.dumps(rec) + "\n")
        return moved
    monkeypatch.setattr(execute, "_resolve_transcript_path", resolve)
    s = _Session(monkeypatch, transcript, looks=[BUSY])
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out.startswith("chat:t1"), client.failed
    assert len(s.sends) == 1
    assert "undelivered" not in client.statuses()


def test_a_snapshot_of_the_composer_is_posted_right_after_the_send(monkeypatch, transcript):
    monkeypatch.setattr(execute, "SNAPSHOT_AFTER_SEND", True)
    snap = _state(typed="", screen="❯ ", running=True)
    _Session(monkeypatch, transcript, looks=[snap, _state(typed=PROMPT)], enter_lands=True)
    client = _Client()

    execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    first = [e["payload"] for e in client.events
             if e["payload"].get("status") == "delivery_snapshot"]
    assert first == [{"status": "delivery_snapshot", "task": "c-you-were-just-brought-into-an-8202",
                      "found": True, "running": True, "line": ""}]


# ── the note names WHY recovery gave up, so causes stop sharing one investigation ──

def test_a_covered_composer_fails_with_its_own_note_and_the_screen(monkeypatch, transcript):
    """A fourth cause: recovery left a
    session whose input box was covered, and nothing recorded what covered it."""
    s = _Session(monkeypatch, transcript, looks=[_state(found=False)], retype_lands=True)
    frame = "⏺ earlier answer\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
    monkeypatch.setattr(cdp_control, "read_terminal", lambda *a, **k: frame)
    client = _Client()

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert len(s.sends) == 1 and s.keys == []
    assert "something other than its input box" in client.failed
    shots = [e["payload"] for e in client.events
             if e["payload"].get("status") == "delivery_screen"]
    assert len(shots) == 1 and shots[0]["reason"] == "composer_not_visible"
    assert "Do you want to proceed?" in shots[0]["screen_tail"]
    undelivered = [e["payload"] for e in client.events
                   if e["payload"].get("status") == "undelivered"]
    assert undelivered[0]["reason"] == "composer_not_visible"


def test_an_unreadable_screen_still_fails_with_the_note(monkeypatch, transcript):
    _Session(monkeypatch, transcript, looks=[_state(found=False)], retype_lands=True)
    client = _Client()       # read_terminal raises (_fast): evidence is best-effort

    out = execute.execute_chat_turn(_cfg(), client, "r-1", _chat_turn())

    assert out == "failed:t1"
    assert "something other than its input box" in client.failed
    assert "delivery_screen" not in client.statuses()


def test_each_cause_gets_a_distinct_fingerprintable_note():
    """auto_debug normalizes away quoted text, ids and numbers before hashing. The
    cause sentences must survive that, or every cause merges into one investigation
    again — so none may be quoted, and no two may be equal."""
    task = "c-you-were-just-brought-into-an-8202"
    base = execute._not_received_note(task)
    notes = {r: execute._not_received_note(task, r) for r in execute._NOT_RECEIVED_CAUSES}
    assert all(n.startswith(base) and n != base for n in notes.values())
    assert len(set(notes.values())) == len(notes)
    # auto_debug._QUOTED: double quotes, backticks, and a single quote that is not
    # an apostrophe ("session's" is fine).
    quoted = re.compile(r"[\"`“]|(?<!\w)'")
    assert not any(quoted.search(c) for c in execute._NOT_RECEIVED_CAUSES.values())
    assert execute._not_received_note(task, "no_such_reason") == base
