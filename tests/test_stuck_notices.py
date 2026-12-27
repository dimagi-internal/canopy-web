"""A person whose message never ran, or died without an answer, is told by canopy itself:
the `stuck_message` alert source (apps/harness/alerts/stuck_message.py), through the alert
framework's one notification path."""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.canopy_sessions import access, control, lifecycle, transcript_read
from apps.canopy_sessions.consumers import SessionConsumer
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.events.models import Event
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.harness.alerts import stuck_message as stuck
from apps.harness.alerts import turn_failure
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
    monkeypatch.setattr(alerts, "send_to_user", lambda user, title, body, url, **kw: pushes.append((title, url)) or 1)
    return {"jj": jj, "ws": ws, "agent": agent, "box": box, "anchor": anchor, "pushes": pushes}


def tick(now=None) -> int:
    """One alerts tick for this source, its sends run (they wait for the commit). Returns
    how many emails it sent."""
    before = len(mail.outbox)
    now = now or timezone.now()
    with TestCase.captureOnCommitCallbacks(execute=True):
        for source in (stuck, turn_failure):   # a message an investigation holds is turn_failure's
            alerts.apply_reconcile(source.KIND, source.reconcile(now), now)
    return len(mail.outbox) - before


def open_alerts():
    return list(Alert.objects.filter(kind=stuck.KIND, status=Alert.OPEN))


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
    assert tick() == 1
    (sent,) = mail.outbox
    assert sent.to == ["jj@dimagi.com"]
    assert "Waiting 15+ min: Trellis hasn't started on your message “Runner set up”" in sent.subject
    assert "It has waited 20 minutes" in sent.body
    assert "Why: The computer that runs Trellis (cloud-live) is on but has not picked it up." in sent.body
    assert "What you need to do: Nothing" in sent.body and "no need to send it again" in sent.body
    assert f"/w/dimagi/sessions/{w['anchor'].pk}" in sent.body
    assert len(w["pushes"]) == 1
    assert tick() == 0
    assert len(mail.outbox) == 1


def test_a_fresh_message_is_not_stuck(w):
    _mail(w, age=10)
    assert tick() == 0


def test_a_message_behind_a_running_one_is_not_stuck_and_its_wait_starts_when_that_ends(w):
    ahead = _mail(w, age=90, key="ahead", status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now() - 80 * M)
    _mail(w, age=60)
    assert tick() == 0
    Turn.objects.filter(pk=ahead.pk).update(status=Turn.DONE, finished_at=timezone.now() - 2 * M)
    assert tick() == 0
    Turn.objects.filter(pk=ahead.pk).update(finished_at=timezone.now() - 16 * M)
    assert tick() == 1


def test_a_message_behind_a_scheduled_run_counts_its_wait_from_when_that_run_ended(w):
    """The run holds the conversation through `canopy_session`, not `chat_session`."""
    run = Turn.objects.create(agent=w["agent"], canopy_session=w["anchor"], origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                              idempotency_key="run", status=Turn.RUNNING, claimed_by=w["box"],
                              claimed_at=timezone.now() - 80 * M)
    _mail(w, age=60)
    assert tick() == 0
    Turn.objects.filter(pk=run.pk).update(status=Turn.DONE, finished_at=timezone.now() - 1 * M)
    assert tick() == 0   # about to be picked up, not 60 minutes stuck
    Turn.objects.filter(pk=run.pk).update(finished_at=timezone.now() - 16 * M)
    assert tick() == 1
    assert "It has waited 16 minutes" in mail.outbox[0].body


def test_each_stuck_conversation_is_one_alert_and_a_second_message_in_it_adds_none(w):
    _mail(w)
    _mail(w, key="again")   # behind the first, in the same conversation
    other = Session.objects.create(agent=w["agent"], workspace=w["ws"], origin=Session.ORIGIN_RUNNER, title="Other")
    _mail(w, key="other", chat_session=other, origin_ref={"subject": "Other"})
    assert tick() == 2
    assert len(open_alerts()) == 2
    assert tick() == 0   # still stuck: still the same two alerts, nobody told again


def test_the_alert_closes_by_itself_once_the_message_starts(w):
    turn = _mail(w)
    tick()
    (alert,) = open_alerts()
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now())
    tick()
    alert.refresh_from_db()
    assert alert.status == Alert.RESOLVED and alert.resolved_reason == Alert.REASON_SOURCE


def test_the_alert_closes_once_the_message_is_answered_by_a_newer_one(w):
    _over(w, Turn.FAILED)
    tick()
    (alert,) = open_alerts()
    _mail(w, age=1, key="resent")
    tick()
    alert.refresh_from_db()
    assert alert.status == Alert.RESOLVED


@pytest.mark.parametrize("fields", [
    {"origin": Turn.ORIGIN_CANOPY_SCHEDULER}, {"initiator_kind": "agent"}, {"initiator_user": None},
    {"origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "initiator_kind": "system", "initiator_via": "report_back"},
    {"origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "initiator_kind": "user", "initiator_via": "report_back"},
])
def test_work_no_person_sent_tells_nobody(w, fields):
    turn = _mail(w, **fields)
    assert tick() == 0
    Turn.objects.filter(pk=turn.pk).update(status=Turn.FAILED, finished_at=timezone.now() - 5 * M)
    assert tick() == 0


def test_someone_outside_the_workspace_is_not_written_to(w):
    _mail(w, initiator_user=User.objects.create_user("out", "out@example.com", "pw"))
    assert tick() == 0


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST, Turn.CANCELLED])
def test_a_message_that_died_without_an_answer_is_told(w, status):
    _over(w, status, result_note="the box went away")
    assert tick() == 1
    assert "Trellis couldn't finish" in mail.outbox[0].subject or "cut off" in mail.outbox[0].subject
    assert "What canopy recorded: the box went away" in mail.outbox[0].body


def test_a_stop_somebody_made_is_not_news(w):
    turn = _over(w, Turn.CANCELLED)
    turn.events.create(seq=1, kind="cancel_requested", payload={"by": "JJ"})
    assert tick() == 0


def test_a_message_already_resent_is_not_news(w):
    _over(w, Turn.LOST)
    _mail(w, age=1, key="resent")
    assert tick() == 0


def test_a_private_conversation_is_never_named(w, monkeypatch):
    monkeypatch.setattr(stuck.sensitivity, "is_sensitive", lambda _t: True)
    _mail(w)
    tick()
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


# --- one alert per fault, in the framework ----------------------------------------------

def test_the_sender_sees_their_stuck_alert_in_their_alert_list_and_may_dismiss_it(w, client):
    _mail(w)
    tick()
    (alert,) = open_alerts()
    client.force_login(w["jj"])
    (row,) = [r for r in client.get("/api/me/alerts/").json() if r["kind"] == stuck.KIND]
    assert [a["id"] for a in row["actions"]] == ["open", "dismiss"]
    assert row["actions"][0]["href"] == f"/w/dimagi/sessions/{w['anchor'].pk}"
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=bo, workspace=w["ws"], role=WorkspaceMembership.OWNER)
    client.force_login(bo)
    assert [r for r in client.get("/api/me/alerts/").json() if r["kind"] == stuck.KIND] == []   # not theirs
    client.force_login(w["jj"])
    assert client.post(f"/api/me/alerts/{alert.pk}/act", {"action": "dismiss"},
                       content_type="application/json").status_code == 200
    alert.refresh_from_db()
    assert alert.status == Alert.DISMISSED
    assert tick() == 0   # still stuck, dismissed: it stays off their list and nobody is told again


def test_nobody_on_it_is_unassigned_and_the_sender_is_informed(w):
    _over(w, Turn.FAILED)
    tick()
    (alert,) = open_alerts()
    assert alert.handler_user_id is None and alert.handler_agent_id is None
    assert alert.events.filter(kind="notified", payload__informed__startswith="turn:").count() == 1
