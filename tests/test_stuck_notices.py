"""A person whose message never ran, or died without an answer, is told by canopy itself."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import access, control, lifecycle, transcript_read
from apps.canopy_sessions.consumers import SessionConsumer
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.events.models import Event
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.push import stuck
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
M = dt.timedelta(minutes=1)


@pytest.fixture
def w(monkeypatch):
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(user=jj, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, owner=jj)
    box = Runner.objects.create(name="cloud-live", kind=Runner.CLOUD, owner=jj, workspace=ws, status=Runner.ONLINE,
                                last_heartbeat_at=timezone.now(), capabilities={"sessions": True},
                                last_claim_poll_at=timezone.now() - 106 * M)
    RunnerAssignment.objects.create(agent=agent, runner=box, rank=0)
    anchor = Session.objects.create(agent=agent, workspace=ws, origin=Session.ORIGIN_RUNNER, title="Runner set up")
    pushes = []
    monkeypatch.setattr(stuck, "send_to_user", lambda user, title, body, url, **kw: pushes.append((title, url)) or 1)
    return {"jj": jj, "ws": ws, "agent": agent, "box": box, "anchor": anchor, "pushes": pushes}


def _mail(w, *, age=20, key="m1", **fields):
    values = {"chat_session": w["anchor"], "origin": Turn.ORIGIN_EMAIL, "idempotency_key": key,
              "initiator_kind": "user", "initiator_user": w["jj"], "origin_ref": {"subject": "Runner set up"}, **fields}
    turn = Turn.objects.create(**values)
    Turn.objects.filter(pk=turn.pk).update(created_at=timezone.now() - age * M)
    turn.refresh_from_db()
    return turn


def _over(w, status, **fields):
    now = timezone.now()
    return _mail(w, age=60, status=status, claimed_by=w["box"], claimed_at=now - 9 * M,
                 finished_at=now - 5 * M, **fields)


def test_a_message_nobody_picked_up_is_told_to_its_sender_once(w):
    _mail(w)
    assert stuck.notify_stuck() == 1
    (sent,) = mail.outbox
    assert sent.to == ["jj@dimagi.com"]
    assert "Waiting 15+ min: Trellis hasn't started on your message “Runner set up”" in sent.subject
    assert "It has waited 20 minutes" in sent.body
    assert "Why: The computer that runs Trellis (cloud-live) is on but has not picked it up." in sent.body
    assert "What you need to do: Nothing" in sent.body and "no need to send it again" in sent.body
    assert f"/w/dimagi/sessions/{w['anchor'].pk}" in sent.body
    assert len(w["pushes"]) == 1
    assert stuck.notify_stuck() == 0
    assert len(mail.outbox) == 1


def test_a_fresh_message_is_not_stuck(w):
    _mail(w, age=10)
    assert stuck.notify_stuck() == 0


def test_a_message_behind_a_running_one_is_not_stuck_and_its_wait_starts_when_that_ends(w):
    ahead = _mail(w, age=90, key="ahead", status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now() - 80 * M)
    _mail(w, age=60)
    assert stuck.notify_stuck() == 0
    Turn.objects.filter(pk=ahead.pk).update(status=Turn.DONE, finished_at=timezone.now() - 2 * M)
    assert stuck.notify_stuck() == 0
    Turn.objects.filter(pk=ahead.pk).update(finished_at=timezone.now() - 16 * M)
    assert stuck.notify_stuck() == 1


def test_several_stuck_messages_make_one_email_and_one_conversation_one_line(w):
    _mail(w)
    _mail(w, key="again")
    other = Session.objects.create(agent=w["agent"], workspace=w["ws"], origin=Session.ORIGIN_RUNNER, title="Other")
    _mail(w, key="other", chat_session=other, origin_ref={"subject": "Other"})
    assert stuck.notify_stuck() == 1
    (sent,) = mail.outbox
    assert "2 of your messages" in sent.subject
    assert sent.body.count("Open the session:") == 2


@pytest.mark.parametrize("fields", [
    {"origin": Turn.ORIGIN_CANOPY_SCHEDULER}, {"initiator_kind": "agent"}, {"initiator_user": None},
])
def test_work_no_person_sent_tells_nobody(w, fields):
    _mail(w, **fields)
    assert stuck.notify_stuck() == 0


def test_someone_outside_the_workspace_is_not_written_to(w):
    _mail(w, initiator_user=User.objects.create_user("out", "out@example.com", "pw"))
    assert stuck.notify_stuck() == 0


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST, Turn.CANCELLED])
def test_a_message_that_died_without_an_answer_is_told(w, status):
    _over(w, status, result_note="the box went away")
    assert stuck.notify_stuck() == 1
    assert "Trellis couldn't finish" in mail.outbox[0].subject or "cut off" in mail.outbox[0].subject
    assert "What canopy recorded: the box went away" in mail.outbox[0].body


def test_a_stop_somebody_made_is_not_news(w):
    turn = _over(w, Turn.CANCELLED)
    turn.events.create(seq=1, kind="cancel_requested", payload={"by": "JJ"})
    assert stuck.notify_stuck() == 0


def test_a_message_already_resent_is_not_news(w):
    _over(w, Turn.LOST)
    _mail(w, age=1, key="resent")
    assert stuck.notify_stuck() == 0


def test_a_private_conversation_is_never_named(w, monkeypatch):
    monkeypatch.setattr(stuck.sensitivity, "is_sensitive", lambda _t: True)
    _mail(w)
    stuck.notify_stuck()
    assert "Runner set up" not in mail.outbox[0].subject + mail.outbox[0].body


# --- the work session of a mail ----------------------------------------------

def _work(w, turn):
    s = Session.objects.create(agent=w["agent"], workspace=w["ws"], origin=Session.ORIGIN_RUNNER, title="work")
    RunnerBinding.objects.create(session=s, runner=w["box"], session_key="cli-1")
    Turn.objects.filter(pk=turn.pk).update(canopy_session=s)
    return s


def test_stopping_the_work_session_of_a_mail_stops_its_turn_and_records_who(w):
    turn = _mail(w, status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now())
    work = _work(w, turn)
    assert control.stop_session(work, by="JJ") == "turns"
    assert turn.events.get(kind="cancel_requested").payload == {"by": "JJ"}
    event = Event.objects.get(kind=lifecycle.STOP_REQUESTED)
    assert event.payload["session"] == str(work.pk) and event.payload["route"] == "turns"


def test_an_interrupt_keeps_who_asked(w):
    work = _work(w, _mail(w, status=Turn.DONE))
    assert control.stop_session(work, by="JJ") == "session"
    work.runner_binding.refresh_from_db()
    assert work.runner_binding.pending_interrupt["by"] == "JJ"
    assert Event.objects.get(kind=lifecycle.STOP_REQUESTED).payload["route"] == "session"


def test_the_stop_button_on_the_session_socket_names_the_person(w):
    consumer = SessionConsumer()
    consumer.session = _work(w, _mail(w, status=Turn.DONE))
    consumer.scope = {"user": w["jj"]}
    assert consumer._stop_session() == "session"
    assert Event.objects.get(kind=lifecycle.STOP_REQUESTED).payload["actor"]["user_id"] == w["jj"].pk


def test_a_queued_mail_is_not_withdrawn_by_its_past_work_session(w):
    turn = _mail(w)
    control.stop_session(_work(w, turn))
    turn.refresh_from_db()
    assert turn.status == Turn.QUEUED


def test_mail_you_sent_is_started_by_you_and_its_thread_is_as_recent_as_its_last_mail(w):
    old = timezone.now() - dt.timedelta(days=3)
    Session.objects.filter(pk=w["anchor"].pk).update(created_at=old)
    turn = _mail(w)
    work = _work(w, turn)
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw")
    assert access.started_by_you_among(w["jj"], [w["anchor"], work]) == {w["anchor"].pk, work.pk}
    assert access.started_by_you_among(bo, [w["anchor"], work]) == set()
    row = transcript_read.with_activity(Session.objects.filter(pk=w["anchor"].pk)).get()
    assert row._activity == turn.created_at == transcript_read.last_activity_at(row, None)
