"""A managed child reports after the conversation that sent it was closed (canopy_sessions/closed_parent.py).

The report goes to the nearest open conversation above, when nobody new would read it there; else it stays on the child,
which its person finds in their attention list until they open or close it.
"""
from __future__ import annotations

import datetime as dt
import uuid
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import attention_blocked, attention_finished, blocked, closed_parent, held_reports, lineage, reaper
from apps.canopy_sessions.models import HeldReport, RunnerBinding, Session, SessionOwnershipEvent, SessionParticipant
from apps.harness import runner_requirements as rr
from apps.harness.models import Turn
from apps.workspaces.models import WorkspaceMembership
from tests.token_helpers import pat_client

from .fixtures.accounts import logged_in
from .fixtures.session_ownership import _dispatched_turn, _managed_child, _reports_in_parent, w  # noqa: F401
from .test_managed_child_signals import _bind, _reply
from .test_managed_reports_back import _closeout, _end, _nobody_dispatched, _report

pytestmark = pytest.mark.django_db
_WORLD = w
SECRET = "The answer is 42."


@pytest.fixture(autouse=True)
def _turns_stay_queued(settings):
    settings.CHAT_STUB_EXECUTOR = False


def _close(session):
    Session.objects.filter(pk=session.pk).update(status=Session.ARCHIVED)


def _below(w, sender):
    """A managed child of `sender`, itself managed by Ada's conversation with jj, and the child's live turn."""
    sent = Turn.objects.create(canopy_session=sender, agent=w["hal"], origin=Turn.ORIGIN_API, prompt="split it",
                               status=Turn.DONE, idempotency_key=uuid.uuid4().hex, initiator_kind="user",
                               initiator_user=w["jj"], initiator_assurance="session")
    child = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="grandchild", ownership="managed",
                                   owner_agent=w["hal"], parent_session=sender, parent_turn=sent,
                                   created_by=w["hal"].user, relation="dispatch")
    SessionParticipant.objects.create(session=child, user=w["jj"], role=SessionParticipant.EDITOR)
    return child, _dispatched_turn(child, w)


def _chain(w):
    """jj's chat with Ada (open) > Hal's managed session (closed) > its managed child, at work."""
    sender = _managed_child(w)
    child, turn = _below(w, sender)
    _close(sender)
    return sender, child, turn


def _alone(w):
    """jj's chat with Ada (closed, nothing above it) > its managed child, at work."""
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    _close(w["parent"])
    return child, turn


def _say(w, turn, kind="final", summary=SECRET, **body):
    return _report(pat_client(w["hal"].user), {"turn_id": str(turn.pk), "summary": summary, "kind": kind, **body})


def _finished(user):
    return attention_finished.items(SimpleNamespace(user=user), slugs={"dimagi"})


def _blocked(user):
    return attention_blocked.items(SimpleNamespace(user=user), slugs={"dimagi"})


def _kept(w, child, r):
    """The report stayed on the child: no turn anywhere, and the answer says so."""
    assert r.status_code == 200, r.content
    assert (r.json()["status"], r.json()["turn_id"]) == ("recorded", None)
    assert not Turn.objects.filter(prompt__startswith="REPORT BACK").exists()
    child.refresh_from_db()
    assert (child.metadata or {}).get(lineage.REPORTS_KEY)


# -- (a) the nearest open conversation above ---------------------------------------------

@pytest.mark.parametrize("kind", ["final", "progress", "blocked", "decided"])
def test_it_goes_to_the_open_conversation_above_and_says_where_it_came_from(w, kind):
    sender, child, turn = _chain(w)
    r = _say(w, turn, kind)
    assert r.status_code == 200, r.content
    report = _reports_in_parent(w).get()
    assert r.json()["status"] == "sent" and r.json()["turn_id"] == str(report.pk)
    assert "nearest open conversation above" in r.json()["message"]
    assert SECRET in report.prompt and str(sender.pk) in report.prompt and "closed" in report.prompt
    assert "dispatched from this conversation" not in report.prompt
    assert (report.initiator_kind, report.initiator_user) == ("system", w["jj"])
    child.refresh_from_db()
    assert (child.reported_back_at is not None) == (kind == "final")
    assert blocked.is_unanswered(child) == (kind == "blocked")
    assert not _finished(w["jj"])                           # heard above: not on the list as well
    sender.refresh_from_db()
    assert sender.status == Session.ARCHIVED and not Turn.objects.filter(chat_session=sender).exists()


def test_a_relayed_close_out_goes_there_once(w, django_capture_on_commit_callbacks):
    _sender, child, turn = _chain(w)
    assert _closeout(w, turn).status_code == 201
    _end(turn, django_capture_on_commit_callbacks)
    assert "https://x/pr/2" in _reports_in_parent(w).get().prompt
    assert _closeout(w, turn).status_code == 201
    assert _reports_in_parent(w).count() == 1
    child.refresh_from_db()
    assert child.reported_back_at is not None


def test_a_closed_sender_with_no_agent_is_no_error(w):
    """A project's session, whose dispatched turns name no agent either."""
    sender, _child, turn = _chain(w)
    Turn.objects.create(canopy_session=sender, project="acme", origin=Turn.ORIGIN_API, prompt="x", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["jj"],
                        initiator_assurance="session")
    Session.objects.filter(pk=sender.pk).update(agent=None)
    assert _say(w, turn).json()["status"] == "sent" and _reports_in_parent(w).count() == 1


def test_closed_conversations_on_the_way_are_passed_over(w):
    sender = _managed_child(w)
    middle, _ = _below(w, sender)
    child, turn = _below(w, middle)
    _close(sender)
    _close(middle)
    assert _say(w, turn).json()["status"] == "sent"
    assert str(middle.pk) in _reports_in_parent(w).get().prompt


def test_a_newer_report_replaces_the_unread_update_above(w):
    _sender, _child, turn = _chain(w)
    for kind, words in (("progress", "half"), ("final", "whole")):
        assert _say(w, turn, kind, words).status_code == 200
    first, last = _reports_in_parent(w).order_by("created_at")
    assert (first.status, last.status) == (Turn.CANCELLED, Turn.QUEUED) and "It replaces 1 earlier" in last.prompt


def test_an_update_with_nothing_new_waits_for_its_next_turn(w):
    _sender, child, turn = _chain(w)
    r = _say(w, turn, "progress", nothing_new_for_person=True)
    assert r.json()["status"] == "held" and "nearest open conversation above" in r.json()["message"]
    assert HeldReport.objects.get(session=child).parent_id == w["parent"].pk and not _reports_in_parent(w).exists()


def test_the_same_update_again_is_held_there_too(w):
    _sender, _child, turn = _chain(w)
    _say(w, turn, "progress")
    _reports_in_parent(w).update(status=Turn.DONE)
    assert _say(w, turn, "progress").json()["status"] == "held"
    assert _reports_in_parent(w).count() == 1


def test_opened_again_the_sender_hears_it_itself(w):
    sender, _child, turn = _chain(w)
    Session.objects.filter(pk=sender.pk).update(status=Session.ACTIVE)
    _say(w, turn)
    assert not _reports_in_parent(w).exists() and Turn.objects.filter(chat_session=sender).count() == 1


# -- who would read it: never anybody new -------------------------------------------------

def _mate_joins(w, sender, child):
    SessionParticipant.objects.create(session=w["parent"], user=w["mate"], role=SessionParticipant.VIEWER)


def _slack(w, sender, child):
    Session.objects.filter(pk=w["parent"].pk).update(metadata={"slack_thread": "T1:C1:1.1"})


def _email(w, sender, child):
    Session.objects.filter(pk=w["parent"].pk).update(metadata={"email_thread_key": "t-1"})


def _make_private(session):
    Session.objects.filter(pk=session.pk).update(metadata={rr.METADATA_KEY: ["sensitive_data"]})


def _private_above(w, sender, child):
    _make_private(w["parent"])


def _private_child(w, sender, child):
    _make_private(child)


def _private_sender(w, sender, child):
    _make_private(sender)


def _words_deleted_above(w, sender, child):
    Session.objects.filter(pk=w["parent"].pk).update(content_deleted_at=timezone.now())


def _senders_words_deleted(w, sender, child):
    Session.objects.filter(pk=sender.pk).update(content_deleted_at=timezone.now())


def _confined_above(w, sender, child):
    _bind(w["parent"], w)
    RunnerBinding.objects.filter(session=w["parent"]).update(session_key="cx-1")


def _another_workspace(w, sender, child):
    from apps.workspaces.models import Workspace

    other = Workspace.objects.create(slug="other", display_name="Other", created_by=w["jj"])
    WorkspaceMembership.objects.create(workspace=other, user=w["jj"], role=WorkspaceMembership.OWNER)
    Session.objects.filter(pk=w["parent"].pk).update(workspace=other)


def _somebody_elses_turn_above(w, sender, child):
    Turn.objects.create(chat_session=w["parent"], origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["mate"],
                        initiator_assurance="session")


def _only_a_viewer_above(w, sender, child):
    Session.objects.filter(pk=w["parent"].pk).update(created_by=w["ada_login"])
    SessionParticipant.objects.filter(session=w["parent"], user=w["jj"]).update(role=SessionParticipant.VIEWER)


def _handed_off(w, sender, child):
    Session.objects.filter(pk=sender.pk).update(ownership="handoff", handoff_to=w["jj"], handoff_reason="yours")


def _sent_for_somebody_else(w, sender, child):
    Turn.objects.filter(pk=w["turn"].pk).update(initiator_user=w["mate"])


def _closed_before_it_sent_this(w, sender, child):
    """The sender finished and closed, somebody wrote in it later, and that work sent the child: not news above."""
    event = SessionOwnershipEvent.objects.create(session=sender, workspace=w["ws"], kind=SessionOwnershipEvent.CLOSED)
    SessionOwnershipEvent.objects.filter(pk=event.pk).update(at=child.created_at - dt.timedelta(minutes=5))


def _an_agent_with_no_login_above(w, sender, child):
    Agent.objects.filter(pk=w["ada"].pk).update(user=None)


def _a_loop(w, sender, child):
    Session.objects.filter(pk=sender.pk).update(parent_session=child)


@pytest.mark.parametrize("shape", [
    _mate_joins, _slack, _email, _private_above, _private_child, _private_sender, _words_deleted_above,
    _senders_words_deleted, _confined_above, _another_workspace, _somebody_elses_turn_above, _only_a_viewer_above,
    _handed_off, _sent_for_somebody_else, _closed_before_it_sent_this, _a_loop,
    _an_agent_with_no_login_above])
def test_it_stays_on_the_child_when_the_one_above_is_not_the_same_peoples(w, shape):
    sender, child, turn = _chain(w)
    shape(w, sender, child)
    _kept(w, child, _say(w, turn))
    row, = _finished(w["jj"])
    assert str(child.pk) in row.url and SECRET not in f"{row.title} {row.body}"
    assert not _finished(w["mate"])


def test_refused_above_after_all_it_stays_on_the_child(w, monkeypatch):
    _sender, child, turn = _chain(w)
    monkeypatch.setattr("apps.canopy_sessions.send_paths.clis.conversation_refusal", lambda s: "that CLI is gone")
    _kept(w, child, _say(w, turn))
    assert len(_finished(w["jj"])) == 1


# -- (b) kept on the child, on its person's list ------------------------------------------

def test_with_nothing_above_the_person_finds_it_finished(w):
    child, turn = _alone(w)
    r = _say(w, turn)
    _kept(w, child, r)
    assert "list of what waits for them" in r.json()["message"] and "closing message" in r.json()["message"]
    assert child.reported_back_at is not None and reaper.has_reported(child)
    row, = _finished(w["jj"])
    assert (row.kind, row.state) == ("session_finished", "your_move") and "closed" in row.body
    assert not _finished(w["mate"]) and not _blocked(w["jj"])


def test_an_update_is_kept_and_nobody_is_told_until_it_finishes(w):
    child, turn = _alone(w)
    for body in ({}, {"nothing_new_for_person": True}):
        r = _say(w, turn, "progress", **body)
        _kept(w, child, r)
        assert "nobody is told" in r.json()["message"]
    assert not _finished(w["jj"]) and not HeldReport.objects.exists() and child.reported_back_at is None
    _say(w, turn)
    assert len(_finished(w["jj"])) == 1


def test_a_blocked_one_waits_for_an_answer_as_ever(w):
    child, turn = _alone(w)
    _kept(w, child, _say(w, turn, "blocked"))
    assert blocked.is_unanswered(child) and len(_blocked(w["jj"])) == 1 and not _finished(w["jj"])
    # Its closing words do not end the wait, and opening it is no answer.
    assert "still counts as blocked" in _say(w, turn).json()["message"]
    assert logged_in(w["jj"]).get(f"/api/canopy-sessions/{child.pk}").status_code == 200
    child.refresh_from_db()
    assert child.reported_back_at is None and blocked.is_unanswered(child)
    assert len(_blocked(w["jj"])) == 1 and not _finished(w["jj"])


def test_a_relayed_close_out_is_kept_too_and_told_after_canopy_closed_the_child(w, django_capture_on_commit_callbacks):
    child, turn = _alone(w)
    _bind(child, w)
    _reply(child, "Built and merged.")
    assert _closeout(w, turn).status_code == 201
    _end(turn, django_capture_on_commit_callbacks)
    child.refresh_from_db()
    assert child.status == Session.ARCHIVED and child.reap_state == "reaped"
    row, = _finished(w["jj"])
    assert not Turn.objects.filter(prompt__startswith="REPORT BACK").exists()
    assert _closeout(w, turn).status_code == 201            # filed again: the same row, no newer
    assert _finished(w["jj"])[0].last_activity_at == row.last_activity_at


def test_the_same_report_again_does_not_bring_it_back_up(w):
    _child, turn = _alone(w)
    _say(w, turn)
    first = _finished(w["jj"])[0].last_activity_at
    _say(w, turn)
    assert _finished(w["jj"])[0].last_activity_at == first
    _say(w, turn, summary="Something else.")
    assert _finished(w["jj"])[0].last_activity_at > first


def test_opening_it_clears_it_and_nobody_elses_look_does(w):
    child, turn = _alone(w)
    _say(w, turn)
    url = f"/api/canopy-sessions/{child.pk}"
    SessionParticipant.objects.create(session=child, user=w["mate"], role=SessionParticipant.VIEWER)
    assert logged_in(w["mate"]).get(url).status_code == 200
    assert pat_client(w["jj"]).get(url).status_code == 200          # a token of theirs: an agent may be reading
    assert len(_finished(w["jj"])) == 1
    assert logged_in(w["jj"]).get(url).status_code == 200
    assert not _finished(w["jj"])
    _say(w, turn)
    assert not _finished(w["jj"]), "the same words again are not news"
    _say(w, turn, summary="Something else.")
    assert len(_finished(w["jj"])) == 1


def test_closing_it_clears_it(w):
    child, turn = _alone(w)
    _say(w, turn)
    assert logged_in(w["jj"]).post(f"/api/canopy-sessions/{child.pk}/close").json()["ok"]
    assert not _finished(w["jj"])


def test_a_report_heard_since_takes_it_off_the_list(w):
    _child, turn = _alone(w)
    _say(w, turn)
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ACTIVE)
    assert _say(w, turn, summary="Now with tests.").json()["status"] == "sent"
    assert not _finished(w["jj"])


def test_it_is_in_the_list_the_page_reads(w):
    child, turn = _alone(w)
    _say(w, turn)
    listed = logged_in(w["jj"]).get("/api/me/attention/").json()
    assert [i["kind"] for i in listed["now"] if i["target"].get("session") == str(child.pk)] == ["session_finished"]


def test_a_private_ones_title_is_not_shown(w):
    child, turn = _alone(w)
    _private_child(w, None, child)
    _say(w, turn)
    row, = _finished(w["jj"])
    assert row.private and child.title not in f"{row.title} {row.body}"


@pytest.mark.parametrize("kind", ["final", "blocked"])
def test_nobody_is_let_in_a_person_who_cannot_open_the_child_is_not_said_to_be_told(w, kind):
    child, turn = _alone(w)
    Agent.objects.filter(pk=w["hal"].pk).update(owner=w["mate"])
    SessionParticipant.objects.filter(session=child).delete()
    WorkspaceMembership.objects.filter(user=w["jj"]).delete()
    r = _say(w, turn, kind)
    assert r.status_code == 409 and "create_agent_task" in r.json()["detail"]
    child.refresh_from_db()
    assert not (child.metadata or {}).get(lineage.REPORTS_KEY) and child.reported_back_at is None


def test_a_child_whose_words_were_deleted_is_not_said_to_be_listed(w):
    child, turn = _alone(w)
    Session.objects.filter(pk=child.pk).update(content_deleted_at=timezone.now())
    assert _say(w, turn).status_code == 409 and not _finished(w["jj"])


# -- what stays as it was --------------------------------------------------------------------

def test_with_no_person_behind_it_it_is_recorded_as_before(w):
    child, turn = _alone(w)
    _nobody_dispatched(w)
    r = _say(w, turn)
    _kept(w, child, r)
    assert "no person stands behind" in r.json()["message"]
    assert _say(w, turn, "blocked").status_code == 409


def test_a_child_somebody_else_took_up_reports_to_nobody(w):
    child, turn = _alone(w)
    event = SessionOwnershipEvent.objects.create(session=child, workspace=w["ws"], kind=SessionOwnershipEvent.CLOSED)
    SessionOwnershipEvent.objects.filter(pk=event.pk).update(at=turn.created_at - dt.timedelta(minutes=5))
    Turn.objects.filter(pk=turn.pk).update(initiator_user=w["jj"])
    r = _say(w, turn)
    assert r.status_code == 409 and "somebody else has written" in r.json()["detail"] and not _finished(w["jj"])


def test_a_persons_own_report_and_a_session_no_agent_manages_are_refused_as_before(w):
    child, _turn = _alone(w)
    own = {"session_id": str(child.pk), "summary": "I did it"}
    r = _report(logged_in(w["jj"]), own)
    assert r.status_code == 409 and "is closed" in r.json()["detail"]
    Session.objects.filter(pk=child.pk).update(ownership="handoff", handoff_to=w["jj"], handoff_reason="yours")
    assert _report(logged_in(w["jj"]), own).status_code == 409 and not _finished(w["jj"])


def test_what_the_one_above_is_held_to_is_asked_when_the_report_comes(w):
    """Read each time, never kept: it was theirs alone when the work was sent, and is not any more."""
    sender, child, _turn = _chain(w)
    assert closed_parent.above(child, w["jj"]) == w["parent"]
    _mate_joins(w, sender, child)
    assert closed_parent.above(Session.objects.get(pk=child.pk), w["jj"]) is None
    assert held_reports.not_given(child) == []
