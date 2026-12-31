"""An update that says it has nothing new for the person starts no turn in the parent (apps/canopy_sessions/held_reports.py).

A child's every update started a turn of its parent, which each time wrote its person the same open requests. One marked
`nothing_new_for_person` is kept for the parent's next turn instead. Beside that: nothing the parent waits for is held,
nothing held is lost, and a child that then stops still wakes its parent.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent, AgentGrant
from apps.canopy_sessions import child_signals, content_deletion, held_reports, lineage_api, reopened, services, session_state
from apps.canopy_sessions.models import HeldReport, Session, SessionParticipant
from apps.harness import caller_context, sensitivity
from apps.harness.models import Turn
from apps.harness.turn_close import close_turn
from apps.retention import services as retention
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.access_helpers import allow
from tests.token_helpers import agent_client, pat_client

from .fixtures.session_ownership import _dispatched_turn, _managed_child, _reports_in_parent, w  # noqa: F401
from .test_managed_child_signals import _bind, _child_turn, _end, _reply, _told
from .test_managed_reports_back import _closeout, _nobody_dispatched, _report

pytestmark = pytest.mark.django_db
_WORLD = w


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


def _say(w, child, words="tests at 40%", **body):
    """The child's update, as the agent managing it sends it, marked as nothing new unless `body` says otherwise."""
    return _report(pat_client(w["ada_login"]), {
        "session_id": str(child.pk), "summary": words, "kind": "progress", "nothing_new_for_person": True, **body})


def _parent_turn(w, **fields):
    """The parent's next turn, whatever started it."""
    Turn.objects.filter(chat_session=w["parent"], status=Turn.RUNNING).update(status=Turn.DONE)
    turn = _child_turn(w["parent"])
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, **fields)
    return Turn.objects.get(pk=turn.pk)


def _held_in(turn, **kwargs):
    block = caller_context.build(turn, **kwargs).get("held_reports")
    return [r["text"] for r in block["reports"]] if block else []


# -- held ---------------------------------------------------------------------------------------

def test_it_starts_no_turn_and_waits_for_the_parents_next_one(w):
    child = _managed_child(w)
    r = _say(w, child)
    assert (r.status_code, r.json()["status"], r.json()["turn_id"]) == (200, "held", None), r.content
    assert not _reports_in_parent(w).exists()
    turn = _parent_turn(w)
    env = caller_context.build(turn)
    assert env["held_reports"]["reports"][0] == {
        "session_id": str(child.pk), "at": env["held_reports"]["reports"][0]["at"], "text": "tests at 40%",
        "written_by": {"name": "Ada", "agent": "ada"}, "for_person": "jj@dimagi.com"}
    assert "held_reports" in env["situational_tools"]["tools"][0]["use_when"]
    assert _held_in(turn) == ["tests at 40%"]             # the same turn may read it again
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED)
    again = _parent_turn(w)
    assert _held_in(again) == ["tests at 40%"]            # the turn that was given it never finished
    assert _held_in(_parent_turn(w)) == []                # and that one did


def test_a_report_that_says_nothing_about_it_goes_as_before(w):
    r = _report(pat_client(w["ada_login"]), {"session_id": str(_managed_child(w).pk), "summary": "half", "final": False})
    assert r.json()["status"] == "sent" and _reports_in_parent(w).count() == 1


@pytest.mark.parametrize("body", [{"kind": "blocked"}, {"kind": "decided"}, {"kind": "final"}, {"kind": "", "final": True}])
def test_what_the_parent_waits_for_is_never_held(w, body):
    r = _say(w, _managed_child(w), **body)
    assert r.json()["status"] == "sent" and _reports_in_parent(w).count() == 1


ASK = "Waiting on jj for two things: approve the budget, and send the API key."


@pytest.mark.parametrize("words", [ASK, "Shall I delete the old table?", "Please send me the API key.", "Need the API key.",
                                   "Blocked on DNS access from the admin."])
def test_the_mark_decides_whatever_the_words(w, words):
    child = _managed_child(w)
    for _ in range(7):
        assert _say(w, child, words).json()["status"] == "held"
    assert not _reports_in_parent(w).exists()


def test_with_nobody_behind_the_dispatch_it_is_recorded_as_any_report(w):
    child = _managed_child(w)
    _nobody_dispatched(w)
    assert _say(w, child).json()["status"] == "recorded"


# -- nothing is lost ----------------------------------------------------------------------------

def test_it_takes_no_unread_update_away(w):
    child = _managed_child(w)
    loud = _say(w, child, "the form is live", nothing_new_for_person=False).json()["turn_id"]
    assert _say(w, child).json()["status"] == "held"
    assert Turn.objects.get(pk=loud).status == Turn.QUEUED


def test_many_of_them_do_not_push_an_unread_report_out_of_the_record(w):
    """A child's record keeps its newest reports only, and what a newer one replaces is read from it."""
    child = _managed_child(w)
    loud = _say(w, child, "the form is live", nothing_new_for_person=False).json()["turn_id"]
    for i in range(25):
        assert _say(w, child, f"step {i}").json()["status"] == "held"
    last = _say(w, child, "all done", kind="final").json()["turn_id"]
    assert Turn.objects.get(pk=loud).status == Turn.CANCELLED
    assert "replaces 1 earlier" in Turn.objects.get(pk=last).prompt


def test_more_than_one_turn_shows_come_with_the_next(w):
    child = _managed_child(w)
    for i in range(25):
        _say(w, child, f"step {i}")
    first, second = _held_in(_parent_turn(w)), _held_in(_parent_turn(w))
    assert first + second == [f"step {i}" for i in range(25)] and second


def test_the_parent_that_closes_the_child_gets_it_in_the_answer(w):
    child, other = _managed_child(w), _managed_child(w)
    _say(w, child, "step 1")
    _say(w, other, "not this one")
    _say(w, child, "all done", kind="final")
    url = f"/api/canopy-sessions/{child.pk}/close?take_reports=true"
    ada = agent_client(w["ada"], w["parent"])
    given = ada.post(url).json()["reports"]
    assert len(given) == 2 and "step 1" in given[0] and str(child.pk) in given[0] and "all done" in given[1]
    assert ada.post(url).json()["reports"] == given       # the first answer may never have arrived
    assert _held_in(_parent_turn(w)) == ["not this one"]


@pytest.mark.parametrize("fields", [{"status": Session.ARCHIVED},
                                    {"status": Session.ARCHIVED, "reap_state": "reaped"}])
def test_a_child_that_ended_without_the_parent_leaves_it_readable(w, fields):
    child = _managed_child(w)
    _say(w, child)
    Session.objects.filter(pk=child.pk).update(**fields)
    assert _held_in(_parent_turn(w)) == ["tests at 40%"]


def test_a_child_that_dies_still_tells_its_parent(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _say(w, child)
    with django_capture_on_commit_callbacks(execute=True):
        close_turn(turn, Turn.LOST, "gone", from_states=[Turn.RUNNING])
    assert _told(w, "child_failed").count() == 1
    assert _held_in(_parent_turn(w)) == ["tests at 40%"]


# -- the parent still wakes ---------------------------------------------------------------------

def test_a_child_that_stops_after_it_wakes_its_parent(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _say(w, child)
    _reply(child, "Stopping here.")
    _end(django_capture_on_commit_callbacks, turn)
    told = _told(w, child_signals.VIA_IDLE).get()
    assert "nothing new for the person" in told.prompt and "sent this conversation no report" not in told.prompt


def test_a_child_that_waits_on_its_own_child_wakes_it_only_when_that_one_stops(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    below = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["ada_login"], title="below",
                                   parent_session=child, ownership="managed", owner_agent=w["hal"])
    working = _child_turn(below)
    _say(w, child)
    _reply(child, "Waiting for the build.")
    _end(django_capture_on_commit_callbacks, turn)
    assert not _told(w, child_signals.VIA_IDLE).exists()
    Turn.objects.filter(pk=working.pk).update(status=Turn.CANCELLED)
    child_signals.idle_tick()
    assert _told(w, child_signals.VIA_IDLE).count() == 1


def test_a_close_out_after_it_is_still_relayed(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    _say(w, child)
    assert _closeout(w, turn).status_code == 201
    _end(django_capture_on_commit_callbacks, turn, reply_landed=False)
    assert "Built the KMC bot" in _reports_in_parent(w).get().prompt


def test_a_private_childs_update_is_sent_since_its_end_is_told_to_nobody(w, monkeypatch):
    child = _managed_child(w)
    real = sensitivity.is_sensitive
    monkeypatch.setattr(sensitivity, "is_sensitive", lambda s: getattr(s, "pk", None) == child.pk or real(s))
    assert _say(w, child).json()["status"] == "sent"


def test_the_child_still_reads_as_waiting_on_its_parent_after_a_block(w):
    child = _managed_child(w)
    _bind(child, w)
    _say(w, child, "Past or January?", kind="blocked")
    _say(w, child)
    child = Session.objects.get(pk=child.pk)
    child._newest_turn_at = timezone.now() - timedelta(hours=1)
    session_state.prime_asked_parent([child])
    assert child._asked_parent


# -- who may send and read it: as any report ----------------------------------------------------

def test_what_is_refused_to_a_report_is_refused_to_it(w, monkeypatch):
    child = _managed_child(w)
    assert _say(w, child, "  ").status_code == 422
    eva = get_user_model().objects.create_user("eva", "eva@dimagi.com")
    WorkspaceMembership.objects.create(workspace=w["ws"], user=eva, role=WorkspaceMembership.VIEWER)
    assert _report(pat_client(eva), {"session_id": str(child.pk), "summary": "x", "kind": "progress",
                                     "nothing_new_for_person": True}).status_code in (403, 404)
    real = sensitivity.is_sensitive
    with monkeypatch.context() as m:
        m.setattr(sensitivity, "is_sensitive", lambda s: getattr(s, "pk", None) == w["parent"].pk or real(s))
        assert _say(w, child).status_code == 403
    with monkeypatch.context() as m:
        m.setattr(reopened, "by_others", lambda s: True)
        assert _say(w, child).status_code == 409
    with monkeypatch.context() as m:
        from apps.canopy_sessions import caller_conversation

        m.setattr(caller_conversation, "is_confined", lambda s: True)
        assert _say(w, child).status_code == 409
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ARCHIVED)
    assert _say(w, child).json()["status"] == "recorded"        # kept on the child (`closed_parent.py`), not held
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ACTIVE)
    assert _held_in(_parent_turn(w)) == [], "a refused one is not kept"


def test_only_the_parents_own_unconfined_turn_is_given_it(w):
    child = _managed_child(w)
    _say(w, child)
    assert _held_in(_parent_turn(w), reader_user=w["jj"]) == []
    assert _held_in(_parent_turn(w, capability="read")) == []
    assert _held_in(_dispatched_turn(child, w)) == []
    assert _held_in(_parent_turn(w)) == ["tests at 40%"]


@pytest.mark.parametrize("whose", ["child", "parent"])
def test_it_goes_with_the_words_of_either_conversation(w, whose):
    child = _managed_child(w)
    _say(w, child)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    content_deletion.delete_content(child if whose == "child" else w["parent"], by=w["jj"])
    assert not HeldReport.objects.exists()


@pytest.mark.parametrize("whose", ["child", "parent"])
def test_retention_takes_it_with_the_old_words_of_either(w, whose):
    child = _managed_child(w)
    _say(w, child)
    now = timezone.now()
    HeldReport.objects.update(created_at=now - timedelta(days=60))
    pk, cutoff = (child if whose == "child" else w["parent"]).pk, now - timedelta(days=30)
    assert pk in retention._chat_candidates(cutoff)
    retention._purge_chat(pk, None, cutoff, SimpleNamespace(add=lambda *a, **k: None), now=now, apply=True)
    assert not HeldReport.objects.exists()


# -- what the parent's agent is told ------------------------------------------------------------

def test_an_update_does_not_ask_for_an_open_request_again(w):
    child = _managed_child(w)
    said = lineage_api.report_back(child, asker=w["jj"], summary="half", kind="progress").prompt.split("<report ")[0]
    assert "say so when it is nothing" not in said
    assert "still open" in said and "only when something about it changed" in said


def test_nor_does_one_after_a_blocked_report(w):
    child = _managed_child(w)
    lineage_api.report_back(child, asker=w["jj"], summary="Past or January?", kind="blocked")
    said = lineage_api.report_back(child, asker=w["jj"], summary="half", kind="progress").prompt.split("<report ")[0]
    assert "said again in full" not in said and "only when something about it changed" in said
    assert "send the answer to that session" in said      # an answer given here still has to reach it


def test_one_that_replaces_unread_updates_does_not_lose_what_they_asked(w):
    child = _managed_child(w)
    lineage_api.report_back(child, asker=w["jj"], summary="Needs a key from jj", kind="progress")
    said = lineage_api.report_back(child, asker=w["jj"], summary="half", kind="progress").prompt.split("<report ")[0]
    assert "asked the person for something" in said


def test_the_child_is_told_of_it_beside_every_prompt(w):
    env = caller_context.build(_child_turn(_managed_child(w)))
    tool = next(t for t in env["situational_tools"]["tools"] if t["name"] == "report_back_to_parent")
    assert "nothing_new_for_person" in tool["use_when"]
    assert "nothing_new_for_person" in env["managed_child"]["report_back"]


# -- a stopped child does not repeat its question -----------------------------------------------

def _stops(w, child, capture, reply, i, *, update="step done"):
    """One turn of the child: a marked update (or none), its closing words, its end. How often its parent was woken."""
    turn = _child_turn(child)
    if update:
        assert _say(w, child, update).json()["status"] == "held"
    _reply(child, reply, index=2 * i + 1)
    _end(capture, turn)
    return _told(w, child_signals.VIA_IDLE).count()


def _read(w, status=Turn.DONE):
    Turn.objects.filter(chat_session=w["parent"], status=Turn.QUEUED).update(status=status)


@pytest.mark.parametrize("update", ["", "Both requests are still open, nothing changed."])
@pytest.mark.parametrize("reply", [ASK, "Both requests are still open,\n\nnothing changed."])
def test_a_child_that_stops_with_the_same_words_wakes_its_parent_once(w, django_capture_on_commit_callbacks, update, reply):
    child = _managed_child(w)
    for i in range(4):
        assert _stops(w, child, django_capture_on_commit_callbacks, reply.upper() if i % 2 else reply, i, update=update) == 1
        _read(w)
        child_signals.idle_tick()
    assert _told(w, child_signals.VIA_IDLE).count() == 1
    assert "is not said again" in _told(w, child_signals.VIA_IDLE).get().prompt


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST, Turn.CANCELLED])
def test_words_the_parent_never_heard_wake_it_again(w, django_capture_on_commit_callbacks, status):
    child = _managed_child(w)
    _stops(w, child, django_capture_on_commit_callbacks, ASK, 0)
    _read(w, status)
    assert _stops(w, child, django_capture_on_commit_callbacks, ASK, 1) == 2


@pytest.mark.parametrize("update", ["", "same"])
@pytest.mark.parametrize("first,then", [
    ("Shall I delete table A?", "Table A is live with customer data. Shall I delete table A?"),
    ("Approve 50 dollars.", "Approve 500 dollars."),
    ("Step 1 done.", "Step 2 done."),
    ("Step 1 is ready. May I run it?", "Step 2 is ready. May I run it?"),    # another question: a number is a word
])
def test_new_words_beside_old_ones_wake_it_and_are_given_to_it(w, django_capture_on_commit_callbacks, first, then, update):
    child = _managed_child(w)
    _stops(w, child, django_capture_on_commit_callbacks, first, 0, update=update)
    _read(w)
    assert _stops(w, child, django_capture_on_commit_callbacks, then, 1, update=update) == 2
    assert then in _told(w, child_signals.VIA_IDLE).get(status=Turn.QUEUED).prompt


def test_new_words_in_the_held_update_wake_it_too(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    _stops(w, child, django_capture_on_commit_callbacks, "Stopping here.", 0)
    _read(w)
    assert _stops(w, child, django_capture_on_commit_callbacks, "Stopping here.", 1, update="Need the API key.") == 2
    assert "Need the API key." in _told(w, child_signals.VIA_IDLE).get(status=Turn.QUEUED).prompt


@pytest.mark.parametrize("marked", [False, True])
@pytest.mark.parametrize("same_turn", [False, True])
def test_an_update_held_after_a_report_is_given_at_the_stop(w, django_capture_on_commit_callbacks, marked, same_turn):
    """Unmarked, it is held as a repeat although its step is another: the stop must bring it, also in the report's own turn."""
    child = _managed_child(w)
    turn = _child_turn(child)
    assert _say(w, child, "Step 1 is ready. May I run it?", nothing_new_for_person=False).json()["status"] == "sent"
    _read(w)
    if not same_turn:
        _reply(child, "Asked.")
        _end(django_capture_on_commit_callbacks, turn)
        turn = _child_turn(child)
    assert _say(w, child, "Step 2 is ready. May I run it?", nothing_new_for_person=marked).json()["status"] == "held"
    _reply(child, "Asked.", index=3)
    _end(django_capture_on_commit_callbacks, turn)
    assert "Step 2 is ready. May I run it?" in _told(w, child_signals.VIA_IDLE).get().prompt


def test_an_update_that_only_repeats_its_turns_report_does_not_wake_it(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _say(w, child, ASK, nothing_new_for_person=False)
    _read(w)
    _say(w, child, ASK)
    _reply(child, ASK)
    _end(django_capture_on_commit_callbacks, turn)
    assert not _told(w, child_signals.VIA_IDLE).exists()


def _written_in(child, w):
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="go on", status=Turn.DONE,
                        idempotency_key=f"answer-{child.pk}", initiator_kind="user", initiator_user=w["jj"])


def test_after_an_answer_or_a_report_the_same_words_are_news(w, django_capture_on_commit_callbacks):
    answered, reported = _managed_child(w), _managed_child(w)
    for child in (answered, reported):
        _stops(w, child, django_capture_on_commit_callbacks, ASK, 0)
        _read(w)
    _written_in(answered, w)
    assert _say(w, reported, "The form is live", nothing_new_for_person=False).json()["status"] == "sent"
    _read(w)
    assert _stops(w, answered, django_capture_on_commit_callbacks, ASK, 1) == 3
    assert _stops(w, reported, django_capture_on_commit_callbacks, ASK, 1) == 4


# -- the same report again, unmarked ------------------------------------------------------------

def _unmarked(w, child, words, **body):
    return _say(w, child, words, nothing_new_for_person=False, **body).json()["status"]


def test_an_unmarked_update_with_the_same_words_is_held(w):
    child, other = _managed_child(w), _managed_child(w)
    assert _unmarked(w, child, f"Step 1 done. {ASK}") == "sent"
    _read(w)
    assert _unmarked(w, child, f"step 2 done.\n{ASK}") == "held"
    assert _unmarked(w, other, f"Step 2 done. {ASK}") == "sent"     # its parent never heard it from this one


@pytest.mark.parametrize("first,then", [(ASK, f"{ASK} And a domain."), ("Step 1 done.", "Step 2 done."),
                                        ("40 rows moved", "400 rows moved")])
def test_an_unmarked_update_with_other_words_is_sent(w, first, then):
    child = _managed_child(w)
    _unmarked(w, child, first)
    _read(w)
    assert _unmarked(w, child, then) == "sent"


def test_the_same_words_are_sent_when_the_parent_waits_for_them_or_did_not_hear(w):
    child = _managed_child(w)
    _unmarked(w, child, ASK)
    assert _unmarked(w, child, ASK) == "sent"                       # the first is unread: this replaces it
    _read(w, Turn.FAILED)
    assert _unmarked(w, child, ASK) == "sent"
    _read(w)
    assert _unmarked(w, child, ASK, kind="blocked") == "sent"
    _read(w)
    _written_in(child, w)
    assert _unmarked(w, child, ASK) == "sent"                       # somebody asked it something since


# -- the sender's own access, and a conversation made private -----------------------------------

@pytest.mark.parametrize("listed", ["", "read"])
def test_a_sender_the_agent_does_not_work_for_in_full_is_reported_the_normal_way(w, listed):
    AgentGrant.objects.filter(agent=w["ada"]).delete()
    if listed:
        allow(w["ada"], capability=listed)
    child = _managed_child(w)
    for session in (w["parent"], child):
        SessionParticipant.objects.update_or_create(session=session, user=w["mate"],
                                                    defaults={"role": SessionParticipant.EDITOR})
    r = _report(pat_client(w["mate"]), {"session_id": str(child.pk), "summary": "tests at 40%", "kind": "progress",
                                        "nothing_new_for_person": True})
    assert r.status_code == 200 and r.json()["status"] == "sent", r.content
    sent = Turn.objects.get(pk=r.json()["turn_id"])
    assert sent.status == Turn.CANCELLED or sent.capability
    assert not HeldReport.objects.exists()


def test_a_sender_who_lost_that_since_is_not_heard(w, monkeypatch):
    child = _managed_child(w)
    _say(w, child)
    monkeypatch.setattr(held_reports, "_in_full", lambda *a: False)     # as a queued report is asked again at its claim
    assert _held_in(_parent_turn(w)) == []
    assert child_signals.take_reports(child, w["parent"]) == []


def _lose(w, what):
    """jj, whom the held update is for, no longer has the parent's agent; the dispatching turn still names him."""
    if what == "agent":
        w["ada"].delete()
        return
    Agent.objects.filter(pk=w["ada"].pk).update(owner=w["ada_login"])
    Workspace.objects.filter(pk=w["ws"].pk).update(created_by=w["ada_login"])
    AgentGrant.objects.filter(agent=w["ada"]).delete()
    member = WorkspaceMembership.objects.filter(workspace=w["ws"], user=w["jj"])
    if what == "membership":
        member.delete()
    else:
        member.update(role=WorkspaceMembership.EDITOR)


@pytest.mark.parametrize("end", [Turn.DONE, Turn.FAILED])
@pytest.mark.parametrize(("sender", "lost", "told"), [
    ("agent", "", True), ("person", "", True),
    ("person", "grant", False),
    ("agent", "grant", True),       # its own report runs in full whoever it is for, as a queued one does at its claim
    ("agent", "membership", False), ("person", "membership", False),
    ("agent", "agent", False), ("person", "agent", False),
])
def test_no_message_quotes_a_sender_the_agent_no_longer_works_for(
        w, django_capture_on_commit_callbacks, sender, lost, told, end):
    child = _managed_child(w)
    turn = _child_turn(child)
    r = _report(pat_client(w["ada_login" if sender == "agent" else "jj"]), {
        "session_id": str(child.pk), "summary": "Need the API key.", "kind": "progress", "nothing_new_for_person": True})
    assert r.json()["status"] == "held", r.content
    _reply(child, "Stopping here.")
    if lost:
        _lose(w, lost)
    _end(django_capture_on_commit_callbacks, Turn.objects.get(pk=turn.pk), end)
    said = " ".join(Turn.objects.filter(chat_session=w["parent"]).exclude(pk=w["turn"].pk).values_list("prompt", flat=True))
    name = "Ada" if sender == "agent" else w["jj"].get_full_name() or w["jj"].email
    assert (f"{name}, for jj@dimagi.com: “Need the API key.”" in said) is told
    assert ("Need the API key." in said) is told
    parent = Session.objects.get(pk=w["parent"].pk)
    assert bool(held_reports.take(child, parent)) is told
    HeldReport.objects.update(shown_at=None, shown_turn=None)
    assert _held_in(_parent_turn(w)) == (["Need the API key."] if told else [])


def test_a_failed_child_with_nothing_held_quotes_nothing(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    _end(django_capture_on_commit_callbacks, _child_turn(child), Turn.FAILED, reply_landed=False)
    assert "“" not in _told(w, "child_failed").get().prompt


# -- a close-out relayed for the child ----------------------------------------------------------

def _closes_out(w, child, capture, words, *, before=None, **fields):
    """One turn of the child that files a close-out and reports nothing. How many reports its parent was sent."""
    turn = _child_turn(child)
    Turn.objects.filter(pk=turn.pk).update(**fields)
    if before:
        before()
    Turn.objects.filter(pk=turn.pk).update(reported_at=timezone.now(), report_title="Status", report_summary=words)
    _end(capture, Turn.objects.get(pk=turn.pk), reply_landed=False)
    return Turn.objects.filter(chat_session=w["parent"], initiator_via=lineage_api.RELAY_VIA).count()


def test_the_same_close_out_is_relayed_once(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    for words in (ASK, ASK.upper(), ASK.replace(" ", "\n"), ASK):
        assert _closes_out(w, child, django_capture_on_commit_callbacks, words) == 1
        _read(w)
        child_signals.idle_tick()
        Session.objects.filter(pk=child.pk).update(status=Session.ACTIVE)
    assert not _told(w, child_signals.VIA_IDLE).exists()
    child.refresh_from_db()
    newest = child_signals.staleness.driving_turns_of(child).order_by("-created_at").first()
    assert child.reported_back_at >= newest.created_at             # it still counts as having finished
    assert "is not said again" in Turn.objects.get(initiator_via=lineage_api.RELAY_VIA).prompt


@pytest.mark.parametrize("then", ["Step 2 is ready. May I run it?", "It is live. Step 1 is ready. May I run it?"])
def test_a_close_out_with_other_words_is_relayed(w, django_capture_on_commit_callbacks, then):
    child = _managed_child(w)
    _closes_out(w, child, django_capture_on_commit_callbacks, "Step 1 is ready. May I run it?")
    _read(w)
    assert _closes_out(w, child, django_capture_on_commit_callbacks, then) == 2


def test_the_same_close_out_is_relayed_when_it_is_news(w, django_capture_on_commit_callbacks):
    unread, asked, held, own = (_managed_child(w) for _ in range(4))
    say = django_capture_on_commit_callbacks
    n = 0
    for child in (unread, asked, held):
        n = _closes_out(w, child, say, ASK)
        _read(w, Turn.FAILED if child is unread else Turn.DONE)
    assert _closes_out(w, unread, say, ASK) == n + 1                # the parent never read the first
    assert _closes_out(w, asked, say, ASK, initiator_kind="user", initiator_user=w["jj"]) == n + 2  # somebody wrote
    assert _closes_out(w, held, say, ASK, before=lambda: _say(w, held, "Need a domain.")) == n + 3   # and brings that
    _say(w, own, f"Status\n\n{ASK}", nothing_new_for_person=False)
    _read(w)
    assert _closes_out(w, own, say, ASK) == n + 4                   # an update said it; that it is finished is new


@pytest.mark.parametrize("whose", ["child", "parent"])
def test_made_private_its_held_words_go_as_its_messages_do(w, whose):
    child = _managed_child(w)
    _say(w, child)
    services.add_runner_requirements(child if whose == "child" else w["parent"], ["sensitive_data"])
    assert HeldReport.objects.get().text == ""
    if whose == "child":
        assert "read" in _held_in(_parent_turn(w))[0]       # that there was one is still told


def test_a_dispatched_childs_first_turn_is_told_of_the_flag_too(w):
    """Its turn has no chat session, and the plugin prints the tools, not `managed_child`'s own words."""
    for turn in (_dispatched_turn(_managed_child(w), w),
                 _dispatched_turn(None, w, parent_turn=w["turn"], parent_session=w["parent"])):
        tools = {t["name"]: t["use_when"] for t in caller_context.build(turn)["situational_tools"]["tools"]}
        assert "nothing_new_for_person" in tools["report_back_to_parent"]
