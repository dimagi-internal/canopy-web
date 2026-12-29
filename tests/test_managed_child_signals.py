"""What a managed child's parent hears the moment it happens (apps/canopy_sessions/child_signals.py):
the child asks a question, a person answers it there, or a turn ends with no report back. Also
the report kinds (lineage_api), a managed child's message to a session other than its parent,
a send that waits behind a running turn, and where each child stands in the parent's envelope.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.canopy_sessions import (
    child_signals,
    control,
    exports,
    handoff,
    lineage,
    lineage_api,
    ownership,
    send,
    services,
    staleness,
    transcript_read,
)
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.canopy_sessions.transcript_ingest import record_transcript
from apps.harness import caller_context, sweeps
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.harness.signals import session_menu_changed, transcript_rows_streamed
from apps.harness.turn_close import close_turn
from tests.fixtures.accounts import logged_in as _as
from tests.token_helpers import agent_client, pat_client

from .fixtures.session_ownership import _managed_child, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    """A send leaves its turn queued, as for a runner to claim (no inline stub run)."""
    settings.CHAT_STUB_EXECUTOR = False

MENU = {"question": "Move the campaign into the past?", "title": "Dates",
        "options": [{"number": 1, "label": "Into the past", "description": "Dec 2026"},
                    {"number": 2, "label": "Keep January 2027", "description": ""}],
        "questions": [{"index": 0, "question": "Move the campaign into the past?", "header": "Dates",
                       "options": [{"number": 1, "label": "Into the past", "description": "Dec 2026"},
                                   {"number": 2, "label": "Keep January 2027", "description": ""}]}]}


def _told(w, via):
    return Turn.objects.filter(chat_session=w["parent"], initiator_via=via)


def _child_turn(child, status=Turn.RUNNING):
    return Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="x", status=status,
                               idempotency_key=uuid.uuid4().hex)


def _reply(child, text, index=1):
    Message.objects.create(session=child, role=Message.USER, plaintext="go", typed=True, turn_index=index - 1)
    Message.objects.create(session=child, role=Message.ASSISTANT, plaintext=text, turn_index=index)


def _end(capture, turn, status=Turn.DONE, *, reply_landed=True):
    """End `turn`. `reply_landed`: the runner's note is what the session last said."""
    child = turn.chat_session or turn.canopy_session
    last = child.messages.filter(role=Message.ASSISTANT).order_by("-turn_index").first()
    note = last.plaintext if reply_landed and last else "the closing words"
    with capture(execute=True):
        assert close_turn(turn, status, note, from_states=[Turn.RUNNING])


def _bind(child, w, **fields):
    return RunnerBinding.objects.create(**{"session": child, "runner": w["box"], "session_key": f"k-{child.pk}",
                                           "reported_at": timezone.now(), **fields})


# -- asked ------------------------------------------------------------------------------------

def test_a_question_in_a_managed_child_reaches_the_parent_once(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    _child_turn(child)
    for _ in range(2):
        with django_capture_on_commit_callbacks(execute=True):
            session_menu_changed.send(sender=RunnerBinding, session_id=child.pk, menu=MENU, new_ask=True)
    told = _told(w, child_signals.VIA_ASKED).get()
    assert "WAITING ON A DECISION" in told.prompt and "Move the campaign into the past?" in told.prompt
    assert "1. Into the past — Dec 2026" in told.prompt and "2. Keep January 2027" in told.prompt
    assert f"answer_menu on session {child.pk}" in told.prompt
    assert (told.initiator_kind, told.initiator_user) == ("system", w["jj"])


def test_a_restamp_a_retraction_or_an_unmanaged_session_says_nothing(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    with django_capture_on_commit_callbacks(execute=True):
        session_menu_changed.send(sender=RunnerBinding, session_id=child.pk, menu=MENU, new_ask=False)
        session_menu_changed.send(sender=RunnerBinding, session_id=child.pk, menu=None, new_ask=True)
        session_menu_changed.send(sender=RunnerBinding, session_id=w["parent"].pk, menu=MENU, new_ask=True)
    assert not _told(w, child_signals.VIA_ASKED).exists()


def test_a_sensitive_child_s_question_is_not_repeated(w, monkeypatch):
    child = _managed_child(w)
    monkeypatch.setattr(child_signals, "sensitivity", SimpleNamespace(is_sensitive=lambda s: True))
    told = child_signals.tell_asked(child.pk, MENU)
    assert "Move the campaign" not in told.prompt and "private conversation" in told.prompt


# -- answered ---------------------------------------------------------------------------------

def test_a_person_answering_in_the_child_tells_the_parent_what_they_chose(w):
    child = _managed_child(w)
    _bind(child, w, pending_question=MENU)
    r = _as(w["jj"]).post(f"/api/canopy-sessions/{child.pk}/answer-menu", {"option": 1},
                          content_type="application/json")
    assert r.json()["ok"] is True
    told = _told(w, child_signals.VIA_ANSWERED).get()
    assert "“Move the campaign into the past?” → Into the past" in told.prompt
    assert "a decision the person made" in told.prompt


def test_the_managing_agent_answering_is_not_news_to_its_parent(w):
    child = _managed_child(w)
    _bind(child, w, pending_question=MENU)
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/answer-menu", {"option": 2},
                                           content_type="application/json").json()["ok"] is True
    assert not _told(w, child_signals.VIA_ANSWERED).exists()


# -- idle -------------------------------------------------------------------------------------

def test_a_child_whose_turn_ends_without_a_report_tells_the_parent_once(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "Shipped the transplant code. Should I also run it for the four partners?")
    _end(django_capture_on_commit_callbacks, turn)
    told = _told(w, child_signals.VIA_IDLE).get()
    assert "sent this conversation no report" in told.prompt
    assert "Should I also run it for the four partners?" in told.prompt
    assert child_signals.idle_tick() == 0  # the backstop does not tell it again
    assert _told(w, child_signals.VIA_IDLE).count() == 1


def test_closing_the_child_withdraws_what_its_parent_has_not_started_on(w, django_capture_on_commit_callbacks):
    child, other = _managed_child(w), _managed_child(w)
    for c in (child, other):
        turn = _child_turn(c)
        _reply(c, "Both checks passed.")
        _end(django_capture_on_commit_callbacks, turn)
    child_signals.tell_asked(child.pk, MENU)
    assert _told(w, child_signals.VIA_IDLE).filter(status=Turn.QUEUED).count() == 2
    with django_capture_on_commit_callbacks(execute=True):
        assert control.close_session(session=child) == "closed"
    assert [t.status for t in _told(w, child_signals.VIA_ASKED)] == [Turn.CANCELLED]
    left = _told(w, child_signals.VIA_IDLE).get(status=Turn.QUEUED)  # the other child's still arrives
    assert str(other.pk) in left.prompt


def test_a_parent_that_closes_its_child_gets_the_unread_reports_in_the_answer(w):
    """It had read the result, closed the child and said its closing words; the report then started it again."""
    child, other = _managed_child(w), _managed_child(w)
    decided = lineage_api.report_back(child, asker=w["jj"], summary="jj chose the past", kind="decided")
    final = lineage_api.report_back(child, asker=w["jj"], summary="All three done", kind="final")
    others = lineage_api.report_back(other, asker=w["jj"], summary="other work", kind="final")
    assert "reports" not in agent_client(w["ada"], w["parent"]).post(f"/api/canopy-sessions/{child.pk}/close").json()
    final.refresh_from_db()
    assert final.status == Turn.QUEUED                     # a client that does not ask for them loses nothing
    body = agent_client(w["ada"], w["parent"]).post(f"/api/canopy-sessions/{child.pk}/close?take_reports=true").json()
    assert body["reason"] == "already_closed"              # also when canopy closed the finished child first
    assert len(body["reports"]) == 1 and "All three done" in body["reports"][0]
    now = {t.pk: t.status for t in Turn.objects.filter(chat_session=w["parent"])}
    assert [now[t.pk] for t in (decided, final, others)] == [Turn.QUEUED, Turn.CANCELLED, Turn.QUEUED]
    again = agent_client(w["ada"], w["parent"]).post(f"/api/canopy-sessions/{child.pk}/close?take_reports=true").json()
    assert again["reports"] == body["reports"]             # the first answer may never have arrived


def test_a_close_that_fails_half_way_withdraws_nothing(w, monkeypatch):
    child = _managed_child(w)
    for words in ("part one", "part two"):
        lineage_api.report_back(child, asker=w["jj"], summary=words, kind="final")
    calls = []

    def second_fails(*a, **k):
        calls.append(a)
        if len(calls) == 2:
            raise RuntimeError("no")
        return close_turn(*a, **k)

    monkeypatch.setattr(child_signals, "close_turn", second_fails)
    with pytest.raises(RuntimeError):
        child_signals.take_reports(child, w["parent"])
    assert Turn.objects.filter(chat_session=w["parent"], status=Turn.QUEUED).count() == 2


def test_a_report_with_no_words_left_stays_a_message(w):
    child = _managed_child(w)
    final = lineage_api.report_back(child, asker=w["jj"], summary="All done", kind="final")
    Turn.objects.filter(pk=final.pk).update(prompt="")
    assert child_signals.take_reports(child, w["parent"]) == []
    final.refresh_from_db()
    assert final.status == Turn.QUEUED


def test_a_close_out_filed_by_a_turn_still_running_comes_with_the_close(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    Turn.objects.filter(pk=turn.pk).update(reported_at=timezone.now(), report_title="Deck built", report_summary="12 slides")
    lineage_api.report_back(child, asker=w["jj"], summary="fonts are missing", kind="progress")
    Session.objects.filter(pk=child.pk).update(reported_back_at=None)
    child = Session.objects.get(pk=child.pk)               # as the close route reads it
    given = child_signals.take_reports(child, w["parent"])
    assert len(given) == 2 and "fonts are missing" in given[0] and "12 slides" in given[1]
    _end(django_capture_on_commit_callbacks, Turn.objects.get(pk=turn.pk), Turn.CANCELLED)
    assert not Turn.objects.filter(chat_session=w["parent"], status=Turn.QUEUED).exists()


def test_a_report_sent_twice_does_not_withdraw_itself(w):
    child = _managed_child(w)
    first, again = (lineage_api.report_back(child, asker=w["jj"], summary="half", kind="progress", client_id="same")
                    for _ in range(2))
    assert first.pk == again.pk and Turn.objects.get(pk=first.pk).status == Turn.QUEUED


def test_a_child_somebody_else_closes_still_reports_to_its_parent(w):
    elsewhere = Session.objects.create(workspace=w["ws"], agent=w["ada"], created_by=w["jj"], title="another chat")
    for client in (_as(w["jj"]), agent_client(w["ada"], elsewhere)):
        child = _managed_child(w)
        final = lineage_api.report_back(child, asker=w["jj"], summary="All done", kind="final")
        body = client.post(f"/api/canopy-sessions/{child.pk}/close?take_reports=true").json()
        final.refresh_from_db()
        assert body["ok"] and "reports" not in body and final.status == Turn.QUEUED


def test_a_managed_session_with_no_parent_going_quiet_tells_nobody(w):
    child = _managed_child(w)
    Session.objects.filter(pk=child.pk).update(parent_session=None)
    _reply(child, "All done here.")
    turn = _child_turn(child, Turn.DONE)
    Turn.objects.filter(pk=turn.pk).update(finished_at=timezone.now(), result_note="All done here.")
    child_signals._on_reply(child.pk)       # raised: there is no parent to look for unread notices in
    assert not Turn.objects.filter(initiator_via=child_signals.VIA_IDLE).exists()


def test_a_newer_quiet_turn_replaces_the_notice_its_parent_has_not_read(w, django_capture_on_commit_callbacks):
    child, other = _managed_child(w), _managed_child(w)
    for c, index, said in ((other, 1, "Other work."), (child, 1, "First answer."), (child, 3, "Second answer.")):
        turn = _child_turn(c)
        _reply(c, said, index)
        _end(django_capture_on_commit_callbacks, turn)
    waiting = _told(w, child_signals.VIA_IDLE).filter(status=Turn.QUEUED)
    assert sorted(str(child.pk) in t.prompt for t in waiting) == [False, True]  # one per session
    newest = next(t for t in waiting if str(child.pk) in t.prompt)
    assert "Second answer." in newest.prompt and "replaces" in newest.prompt


def test_a_notice_its_parent_is_reading_is_not_replaced(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "First answer.")
    _end(django_capture_on_commit_callbacks, turn)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    _told(w, child_signals.VIA_IDLE).update(status=Turn.RUNNING)
    turn = _child_turn(child)
    _reply(child, "Second answer.", 3)
    _end(django_capture_on_commit_callbacks, turn)
    assert sorted(t.status for t in _told(w, child_signals.VIA_IDLE)) == [Turn.QUEUED, Turn.RUNNING]
    assert "replaces" not in _told(w, child_signals.VIA_IDLE).get(status=Turn.QUEUED).prompt


def test_closing_the_child_leaves_a_notice_its_parent_is_already_reading(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "Both checks passed.")
    _end(django_capture_on_commit_callbacks, turn)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)  # the parent moves on to the notice
    _told(w, child_signals.VIA_IDLE).update(status=Turn.RUNNING)
    with django_capture_on_commit_callbacks(execute=True):
        control.close_session(session=child)
    assert _told(w, child_signals.VIA_IDLE).get().status == Turn.RUNNING


def test_the_parent_is_told_what_the_quiet_child_last_said(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "All 14 links open. " + "x" * child_signals._REPLY_MAX)
    _end(django_capture_on_commit_callbacks, turn)
    told = _told(w, child_signals.VIA_IDLE).get()
    assert "Its last reply: “All 14 links open." in told.prompt and "Read the rest there" in told.prompt
    assert len(told.prompt) < child_signals._REPLY_MAX + 1500


def test_a_report_back_typed_without_its_line_breaks_is_still_canopys(w):
    parent = w["parent"]
    parent.metadata = {**(parent.metadata or {}), services.TRANSCRIPT_SOURCED: True}
    parent.save(update_fields=["metadata"])
    turn = lineage_api.report_back(_managed_child(w), asker=w["jj"], summary="line one\nline two", kind="final",
                                   initiator=who.system(via=lineage_api.REPORT_VIA, accountable=w["jj"]))
    Turn.objects.filter(pk=turn.pk).update(claimed_at=timezone.now())
    _stream(parent, (640, "user", turn.prompt.replace("\n", "")))
    row = parent.messages.get(role=Message.USER, turn_index__gte=640)
    assert (row.author, row.typed) == (None, False)


def test_a_child_that_reported_this_turn_or_is_still_busy_says_nothing(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "Waiting on the transplant session.")
    lineage_api.report_back(child, asker=w["jj"], summary="microplans done", kind="progress")
    _end(django_capture_on_commit_callbacks, turn)
    busy = _managed_child(w)
    first = _child_turn(busy)
    _child_turn(busy, status=Turn.QUEUED)
    _reply(busy, "Part one done.")
    _end(django_capture_on_commit_callbacks, first)
    assert not _told(w, child_signals.VIA_IDLE).exists()


def test_a_final_report_replaces_the_updates_its_parent_has_not_read(w):
    child, other = _managed_child(w), _managed_child(w)
    read = lineage_api.report_back(child, asker=w["jj"], summary="one of three", kind="progress")
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    Turn.objects.filter(pk=read.pk).update(status=Turn.RUNNING)  # the parent is reading this one
    waiting = lineage_api.report_back(child, asker=w["jj"], summary="two of three", kind="progress")
    decided = lineage_api.report_back(child, asker=w["jj"], summary="jj chose the past", kind="decided")
    others = lineage_api.report_back(other, asker=w["jj"], summary="other work", kind="progress")
    final = lineage_api.report_back(child, asker=w["jj"], summary="All three done", kind="final")
    now = {t.pk: t.status for t in Turn.objects.filter(chat_session=w["parent"])}
    assert [now[t.pk] for t in (read, waiting, decided, others, final)] == [
        Turn.RUNNING, Turn.CANCELLED, Turn.QUEUED, Turn.QUEUED, Turn.QUEUED]
    assert "replaces 1 earlier interim update(s)" in final.prompt and "replaces" not in decided.prompt


def test_a_newer_update_replaces_the_ones_its_parent_has_not_read(w):
    child, other = _managed_child(w), _managed_child(w)

    def report(who, words, kind):
        return lineage_api.report_back(who, asker=w["jj"], summary=words, kind=kind)

    first, others = report(child, "one of three", "progress"), report(other, "other work", "progress")
    blocked = report(child, "which past?", "blocked")
    second = report(child, "two of three", "progress")
    last = report(child, "All but the question", "final")        # nobody answered: still blocked
    now = {t.pk: t.status for t in Turn.objects.filter(chat_session=w["parent"])}
    assert [now[t.pk] for t in (first, others, blocked, second, last)] == [
        Turn.CANCELLED, Turn.QUEUED, Turn.QUEUED, Turn.CANCELLED, Turn.QUEUED]
    assert "replaces 1 earlier interim update(s)" in second.prompt
    assert "replaces 2 earlier interim update(s)" in last.prompt  # the one it withdrew had itself replaced one


def test_a_report_reads_the_ones_recorded_since_its_child_was_loaded(w):
    """Two reports sent at the same moment each hold the child as it was before the other."""
    child = _managed_child(w)
    stale = Session.objects.get(pk=child.pk)
    first = lineage_api.report_back(child, asker=w["jj"], summary="one of two", kind="progress")
    final = lineage_api.report_back(stale, asker=w["jj"], summary="both done", kind="final")
    first.refresh_from_db()
    assert first.status == Turn.CANCELLED and "replaces 1 earlier interim update(s)" in final.prompt


def test_messages_to_siblings_are_named_when_the_child_goes_quiet(w, django_capture_on_commit_callbacks):
    child, sibling = _managed_child(w), _managed_child(w)
    turn = _child_turn(child)
    r = pat_client(w["ada_login"]).post(
        f"/api/canopy-sessions/{sibling.pk}/send", {"text": "here is the transplant recipe"},
        content_type="application/json", HTTP_X_CANOPY_PARENT_SESSION=str(child.pk))
    assert "not to the conversation managing you" in r.json()["note"]
    _reply(child, "Done.")
    _end(django_capture_on_commit_callbacks, turn)
    assert f"messaged 1 other session(s) instead ({sibling.pk})" in _told(w, child_signals.VIA_IDLE).get().prompt


def test_the_parent_messaging_its_own_child_gets_no_sibling_note(w):
    child = _managed_child(w)
    r = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/send", {"text": "carry on"},
                                        content_type="application/json",
                                        HTTP_X_CANOPY_PARENT_SESSION=str(w["parent"].pk))
    assert "managing you" not in r.json()["note"]
    assert not (Session.objects.get(pk=child.pk).metadata or {}).get(child_signals.SIDE_SENDS_KEY)


def test_a_child_that_reported_finished_is_closed_when_its_turn_ends(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)  # the dispatching turn is over
    turn = _child_turn(child)
    _reply(child, "All done, PR merged.")
    lineage_api.report_back(child, asker=w["jj"], summary="All done", kind="final")
    _end(django_capture_on_commit_callbacks, turn)
    child.refresh_from_db()
    assert (child.status, child.reap_state) == (Session.ARCHIVED, ownership.REAPED)
    assert not _told(w, child_signals.VIA_IDLE).exists()


def test_the_backstop_tells_once_the_reply_has_arrived(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _child_turn(child)
    _end(django_capture_on_commit_callbacks, turn)  # no reply yet: canopy cannot tell it is idle
    assert not _told(w, child_signals.VIA_IDLE).exists()
    _reply(child, "Built it.")
    assert child_signals.idle_tick() == 1
    assert _told(w, child_signals.VIA_IDLE).count() == 1


def _stream(session, *rows):
    record_transcript(session, [{"index": i, "role": role, "text": text} for i, role, text in rows])
    transcript_rows_streamed.send(sender=Session, session=session, rows=list(rows))


def test_a_remark_from_mid_work_is_never_told_as_the_last_reply(w, django_capture_on_commit_callbacks):
    """The runner ships the closing words after the finish: the parent waits for them."""
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "I can't read the check, so I'll read the run itself.")
    _end(django_capture_on_commit_callbacks, turn, reply_landed=False)
    assert child_signals.idle_tick() == 0
    assert not _told(w, child_signals.VIA_IDLE).exists()
    _stream(child, (64, "assistant", "All three are published."))
    told = _told(w, child_signals.VIA_IDLE).get()
    assert "Its last reply: “All three are published.”" in told.prompt
    assert "read the run itself" not in told.prompt


def test_a_reply_that_cannot_be_matched_is_told_after_the_grace(w, django_capture_on_commit_callbacks):
    """A long turn's note is cut, so it need not end with the reply."""
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "Built it.")
    _end(django_capture_on_commit_callbacks, turn, reply_landed=False)
    Turn.objects.filter(pk=turn.pk).update(finished_at=timezone.now() - staleness.DONE_LANDING_GRACE)
    sweeps.tell_quiet_children()
    assert "Built it." in _told(w, child_signals.VIA_IDLE).get().prompt


def test_canopys_message_is_never_the_persons_line(w, django_capture_on_commit_callbacks):
    """It is accountable to the person, who did not say it: automatic, no author, and queued as Canopy's."""
    parent = w["parent"]
    parent.metadata = {**(parent.metadata or {}), services.TRANSCRIPT_SOURCED: True}
    parent.save(update_fields=["metadata"])
    child = _managed_child(w)
    turn = _child_turn(child)
    _reply(child, "Done.")
    _end(django_capture_on_commit_callbacks, turn)
    told = _told(w, child_signals.VIA_IDLE).get()
    assert told.initiator_user == w["jj"]
    [queued] = send.queued_messages(parent)
    assert queued["author"] == {"name": "Canopy"}
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    Turn.objects.filter(pk=told.pk).update(status=Turn.RUNNING, claimed_at=timezone.now())
    _stream(parent, (640, "user", told.prompt))
    row = parent.messages.get(plaintext=told.prompt)
    assert (row.author, row.typed, row.source_turn_id) == (None, False, told.pk)
    assert transcript_read.is_automatic(row)
    assert exports._speaker(row) == handoff._speaker(row) == "Canopy"
    assert send.queued_messages(parent) == []  # its line landed


# -- report kinds -----------------------------------------------------------------------------

def test_a_blocked_report_says_so_and_leaves_the_work_open(w):
    child = _managed_child(w)
    turn = lineage_api.report_back(child, asker=w["jj"], summary="Past or January?", kind="blocked")
    assert turn.prompt.startswith("REPORT BACK (BLOCKED).") and "put the question to the person" in turn.prompt
    child.refresh_from_db()
    assert child.reported_back_at is None
    assert (child.metadata or {})[lineage.REPORTS_KEY][-1]["kind"] == "blocked"
    decided = lineage_api.report_back(child, asker=w["jj"], summary="jj chose the past", kind="decided")
    assert decided.prompt.startswith("REPORT BACK (DECIDED).")
    assert lineage_api.report_kind("", final=False) == "progress" and lineage_api.report_kind("") == "final"


@pytest.mark.parametrize("kind", ["progress", "final", "blocked"])
def test_a_report_tells_the_relaying_agent_to_settle_its_own_asks(w, kind):
    """Told only to keep every open question, an agent put its own work to the person as decisions."""
    prompt = lineage_api.report_back(_managed_child(w), asker=w["jj"], summary="Two asks", kind=kind).prompt
    told = prompt.split("<report ")[0]
    assert "within your own work and authority you answer or do yourself" in told
    assert "only what is theirs to decide" in told
    assert "open question" not in told
    assert "do not redo it or take it over here" in told  # the reported work itself stays with the child


def test_the_route_takes_a_kind(w):
    child = _managed_child(w)
    r = _as(w["jj"]).post("/api/canopy-sessions/lineage/report-back",
                          {"session_id": str(child.pk), "summary": "need a call", "kind": "blocked"},
                          content_type="application/json")
    assert r.status_code == 200, r.content
    assert Turn.objects.get(pk=r.json()["turn_id"]).prompt.startswith("REPORT BACK (BLOCKED)")


# -- a send that waits ------------------------------------------------------------------------

def test_a_send_behind_a_running_turn_says_it_waits(w):
    child = _managed_child(w)
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="supply chain", status=Turn.RUNNING,
                        claimed_by=w["box"], claimed_at=timezone.now(), idempotency_key=uuid.uuid4().hex)
    body = pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{child.pk}/send", {"text": "decide yourself"},
                                           content_type="application/json").json()
    assert body["queued_behind"] is not None and "stop_session_turn" in body["note"]
    # Not delivered yet, how to see when it is, and how to take it back: by the same sender.
    assert "Not delivered yet" in body["note"] and f"turn_id {body['turn_id']}" in body["note"]
    turn_url = f"/api/harness/turns/{body['turn_id']}"
    assert pat_client(w["ada_login"]).get(turn_url).json()["status"] == "queued"
    taken_back = pat_client(w["ada_login"]).post(f"{turn_url}/cancel", {}, content_type="application/json")
    assert taken_back.status_code == 200 and taken_back.json()["status"] == "cancelled"
    quiet = _managed_child(w)
    assert pat_client(w["ada_login"]).post(f"/api/canopy-sessions/{quiet.pk}/send", {"text": "go"},
                                           content_type="application/json").json()["queued_behind"] is None


def test_a_send_already_claimed_is_never_queued_behind_itself(w):
    """A box can claim the message between the send and its note; the note then
    found the message's own running turn and said it waited behind it."""
    from apps.canopy_sessions import api_lifecycle

    child = _managed_child(w)
    turn = Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_API, prompt="go", status=Turn.QUEUED,
                               idempotency_key=uuid.uuid4().hex)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"],
                                           claimed_at=timezone.now())
    assert turn.status == Turn.QUEUED  # the send's own copy, as the route holds it
    assert api_lifecycle._waits_behind(turn) == (None, "")


# -- the parent's envelope ----------------------------------------------------------------------

def test_the_parent_s_envelope_says_where_each_child_stands(w):
    waiting, silent, finished = _managed_child(w), _managed_child(w), _managed_child(w)
    _bind(waiting, w, pending_question=MENU)
    _child_turn(silent, status=Turn.DONE)
    _child_turn(finished, status=Turn.DONE)
    lineage_api.report_back(finished, asker=w["jj"], summary="done", kind="final")
    env = caller_context.build(w["turn"])
    states = {c["session_id"]: c for c in env["managed_children"]["children"]}
    assert states[str(waiting.pk)]["state"] == child_signals.WAITING
    assert states[str(waiting.pk)]["question"] == "Move the campaign into the past?"
    assert states[str(silent.pk)]["state"] == child_signals.SILENT
    assert states[str(finished.pk)]["state"] == child_signals.FINISHED
    assert states[str(finished.pk)]["last_report"]["kind"] == "final"
    assert "close_session" in env["managed_children"]["do"]
    tools = {t["name"] for t in env["situational_tools"]["tools"]}
    assert {"answer_menu", "close_session"} <= tools


def test_a_conversation_with_no_open_children_has_no_block(w):
    child = _managed_child(w)
    Session.objects.filter(pk=child.pk).update(status=Session.ARCHIVED)
    env = caller_context.build(w["turn"])
    assert env["managed_children"] is None
    assert "answer_menu" not in {t["name"] for t in env["situational_tools"]["tools"]}


def test_the_child_s_envelope_asks_for_a_blocked_report_not_a_question_on_its_page(w):
    child = _managed_child(w)
    turn = Turn.objects.create(canopy_session=child, agent=w["hal"], origin=Turn.ORIGIN_API, prompt="x",
                               status=Turn.RUNNING, idempotency_key=uuid.uuid4().hex)
    text = caller_context.build(turn)["managed_child"]["report_back"]
    assert "`blocked`" in text and "not reports" in text
