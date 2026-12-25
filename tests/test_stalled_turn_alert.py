"""A turn its runner still holds but that has stopped producing anything is flagged to the
session's owner (`apps/harness/alerts/stalled_turn.py`), and never touched."""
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
from apps.canopy_sessions.models import Message, RunnerBinding, Session
from apps.harness import session_sync
from apps.harness.alerts import stalled_turn as stalled
from apps.harness.models import Runner, Turn, TurnEvent
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
M = dt.timedelta(minutes=1)


@pytest.fixture
def w(monkeypatch):
    now = timezone.now()
    owner, other = (User.objects.create_user(n, f"{n}@dimagi.com", "pw") for n in ("owner", "other"))
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=other, workspace=ws, role=WorkspaceMembership.EDITOR)
    login = User.objects.create_user("trellis", "trellis@dimagi-ai.com", "pw")
    agent = Agent.objects.create(slug="trellis", name="Trellis", workspace=ws, owner=owner, user=login)
    box = Runner.objects.create(name="cloud-live", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                status=Runner.ONLINE, last_heartbeat_at=now)
    session = Session.objects.create(agent=agent, workspace=ws, origin=Session.ORIGIN_RUNNER, title="Demo video",
                                     created_by=owner)
    binding = RunnerBinding.objects.create(session=session, runner=box, session_key="k")
    turn = Turn.objects.create(
        chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="t", initiator_kind="user",
        initiator_user=owner, status=Turn.RUNNING, claimed_by=box, claimed_at=now - 200 * M,
        started_at=now - 200 * M, lease_expires_at=now + 14 * M)
    pushes = []
    monkeypatch.setattr(alerts, "send_to_user", lambda user, title, body, url, **kw: pushes.append((user, title)) or 1)
    return {"owner": owner, "other": other, "login": login, "ws": ws, "agent": agent, "box": box,
            "session": session, "binding": binding, "turn": turn, "pushes": pushes}


def event(w, kind, *, ago, **payload):
    seq = w["turn"].events.count() + 1
    e = TurnEvent.objects.create(turn=w["turn"], seq=seq, kind=kind, payload=payload)
    TurnEvent.objects.filter(pk=e.pk).update(ts=timezone.now() - ago * M)


def tick(now=None) -> int:
    before, now = len(mail.outbox), now or timezone.now()
    with TestCase.captureOnCommitCallbacks(execute=True):
        alerts.apply_reconcile(stalled.KIND, stalled.reconcile(now), now)
    return len(mail.outbox) - before


def open_alerts():
    return list(Alert.objects.filter(kind=stalled.KIND, status=Alert.OPEN))


def test_the_source_is_on_the_alerts_tick():
    assert alerts.source_for(stalled.KIND) is stalled


def test_a_turn_silent_on_a_tool_call_that_never_ran_is_told_to_the_sessions_owner_once(w):
    event(w, "assistant", ago=184)
    event(w, "tool_start", ago=183, id="a", name="Bash")
    assert tick() == 1
    (sent,) = mail.outbox
    assert sent.to == ["owner@dimagi.com"]
    assert "Trellis" in sent.subject and "Demo video" in sent.body
    assert f"/w/dimagi/sessions/{w['session'].pk}" in sent.body
    assert [u for u, _ in w["pushes"]] == [w["owner"]]
    assert tick() == 0 and len(open_alerts()) == 1   # still quiet: the same alert, nobody told again


def test_it_flags_and_changes_nothing_about_the_turn(w):
    event(w, "tool_start", ago=183, id="a", name="Bash")
    before = Turn.objects.filter(pk=w["turn"].pk).values().get()
    tick()
    assert Turn.objects.filter(pk=w["turn"].pk).values().get() == before
    assert w["turn"].events.count() == 1


def test_a_turn_that_never_said_anything_is_measured_from_its_start(w):
    assert tick() == 1


@pytest.mark.parametrize("ago", [1, 20, 59])
def test_a_long_build_or_test_run_is_not_a_stall(w, ago):
    event(w, "tool_start", ago=ago, id="a", name="Bash")
    assert tick() == 0


def test_the_runners_own_bookkeeping_is_not_progress(w):
    event(w, "tool_start", ago=183, id="a", name="Bash")
    event(w, "lifecycle", ago=2, event="adopted")
    event(w, "status", ago=1, status="delivered_midturn")
    assert tick() == 1


def test_a_person_chasing_it_is_not_progress_but_a_transcript_row_is(w):
    event(w, "tool_start", ago=183, id="a", name="Bash")
    Message.objects.create(session=w["session"], turn_index=1, role=Message.USER, plaintext="any news?")
    assert tick() == 1
    Message.objects.create(session=w["session"], turn_index=2, role=Message.TOOL_RESULT, plaintext="ok")
    tick()
    assert open_alerts() == []


def test_activity_the_box_reports_for_the_session_or_its_subagents_is_progress(w):
    event(w, "tool_start", ago=183, id="a", name="Agent")
    now = timezone.now()
    RunnerBinding.objects.filter(pk=w["binding"].pk).update(last_interacted_at=now - 5 * M)
    assert tick() == 0
    RunnerBinding.objects.filter(pk=w["binding"].pk).update(
        last_interacted_at=None,
        subagents=[{"agent_id": "x", "updated_at": (now - 5 * M).isoformat().replace("+00:00", "Z")},
                   {"agent_id": "y", "updated_at": None}, {"agent_id": "z", "updated_at": "not a time"}])
    assert tick() == 0


def test_a_turn_waiting_on_a_person_is_not_a_stall(w):
    event(w, "tool_start", ago=183, id="a", name="AskUserQuestion")
    assert tick() == 0
    TurnEvent.objects.all().delete()
    event(w, "tool_start", ago=183, id="b", name="Bash")
    RunnerBinding.objects.filter(pk=w["binding"].pk).update(pending_question={"question": "Allow?"})
    assert tick() == 0
    RunnerBinding.objects.filter(pk=w["binding"].pk).update(pending_question=None)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.NEEDS_HUMAN)
    assert tick() == 0


def ask(w, menu):
    """The box says the turn's agent is on a dialog (`menu`), or no longer (None)."""
    with TestCase.captureOnCommitCallbacks(execute=True):
        session_sync.report_session_menu(w["box"], w["session"].pk, menu)


@pytest.mark.parametrize("sensitive", [False, True])
def test_an_answer_after_hours_starts_the_clock_again(w, monkeypatch, sensitive):
    """A card answered in the morning: the command it held has only just begun."""
    if sensitive:
        monkeypatch.setattr(stalled.sensitivity, "is_sensitive", lambda obj: True)
    event(w, "tool_start", ago=183, id="a", name="Bash")
    ask(w, {"question": "Do you want to proceed?", "options": [{"number": 1, "label": "Yes"}], "source": "acp"})
    assert tick() == 0
    ask(w, None)
    assert tick() == 0 and open_alerts() == []
    asked, ended = w["turn"].events.filter(kind="lifecycle").order_by("seq")
    assert (asked.payload["event"], ended.payload["event"]) == ("asked_person", "ask_ended")
    assert ("question" in asked.payload) is not sensitive
    # ...and an hour of silence after the answer is a stall like any other.
    w["turn"].events.filter(pk=ended.pk).update(ts=timezone.now() - 61 * M)
    assert tick() == 1
    assert "that wait ended at" in mail.outbox[0].body


def test_a_dialog_reported_again_is_recorded_once(w):
    menu = {"question": "Which?", "options": [], "source": "acp"}
    ask(w, {**menu, "observed_at": 1.0})
    ask(w, {**menu, "observed_at": 2.0})
    assert w["turn"].events.filter(payload__event="asked_person").count() == 1


def test_the_alert_says_which_step_it_is_on(w):
    event(w, "tool_start", ago=183, id="a", name="Bash", input={"command": "secret-command"})
    Message.objects.create(session=w["session"], turn_index=1, role=Message.TOOL_USE, content={
        "id": "a", "name": "Bash", "input": {"command": "secret-command", "description": "Run the slow tests"}})
    Message.objects.update(created_at=timezone.now() - 183 * M)
    assert tick() == 1
    assert "still on one step, “Run the slow tests”, with no result since" in mail.outbox[0].body
    assert "secret-command" not in mail.outbox[0].body


def test_the_alert_says_when_it_stopped_between_steps_or_never_began(w):
    since = timezone.now()
    assert "has done nothing since" in stalled._doing(w["turn"], since, words=True)
    event(w, "tool_end", ago=183, tool_use_id="a")
    assert "finished its last step" in stalled._doing(w["turn"], since, words=True)


@pytest.mark.parametrize("fields", [
    {"status": Turn.DONE}, {"status": Turn.QUEUED},
    {"origin": Turn.ORIGIN_LOCAL},   # a person's own open Claude Code window
    # A job: no agent in it, and a time limit of its own.
    {"job": "nightly", "job_repo": "org/repo", "chat_session": None},
])
def test_what_is_not_an_agent_turn_in_flight_is_left_alone(w, fields):
    if "job" in fields:
        fields = {**fields, "agent": w["agent"]}
    Turn.objects.filter(pk=w["turn"].pk).update(**fields)
    assert tick() == 0


def test_a_message_riding_a_running_turn_is_not_a_second_stall(w):
    Turn.objects.create(chat_session=w["session"], origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="r",
                        status=Turn.RUNNING, claimed_by=w["box"], claimed_at=timezone.now() - 100 * M,
                        rides_turn=w["turn"])
    tick()
    assert [a.subject_key for a in open_alerts()] == [f"turn:{w['turn'].pk}"]


def test_a_runner_that_is_gone_is_the_lease_sweeps(w):
    Runner.objects.filter(pk=w["box"].pk).update(last_heartbeat_at=timezone.now() - 60 * M)
    assert tick() == 0


def test_it_closes_when_the_turn_moves_and_a_second_stall_is_told_again(w):
    event(w, "tool_start", ago=183, id="a", name="Bash")
    assert tick() == 1
    event(w, "tool_end", ago=0, tool_use_id="a")
    assert tick() == 0 and open_alerts() == []
    later = timezone.now() + 90 * M
    Runner.objects.filter(pk=w["box"].pk).update(last_heartbeat_at=later)
    real = timezone.now
    try:
        timezone.now = lambda: later
        assert tick(later) == 1
    finally:
        timezone.now = real


def test_a_dispatched_session_is_told_to_the_person_behind_it_never_the_agents_login(w):
    Session.objects.filter(pk=w["session"].pk).update(created_by=w["login"], ownership="managed")
    Turn.objects.filter(pk=w["turn"].pk).update(initiator_user=w["login"], origin=Turn.ORIGIN_API,
                                                origin_ref={"on_behalf_of": {"user_id": w["owner"].pk}})
    assert tick() == 1
    assert mail.outbox[0].to == ["owner@dimagi.com"]


def test_an_agents_own_work_is_told_to_the_agents_owner(w):
    Session.objects.filter(pk=w["session"].pk).update(created_by=None)
    Turn.objects.filter(pk=w["turn"].pk).update(chat_session=None, canopy_session=w["session"], agent=w["agent"],
                                                initiator_user=w["login"], origin=Turn.ORIGIN_API)
    assert tick() == 1
    assert mail.outbox[0].to == ["owner@dimagi.com"]


def test_a_private_conversation_is_never_named(w, monkeypatch):
    monkeypatch.setattr(stalled.sensitivity, "is_sensitive", lambda obj: True)
    event(w, "tool_start", ago=183, id="a", name="Bash")
    Message.objects.create(session=w["session"], turn_index=1, role=Message.TOOL_USE, content={
        "id": "a", "input": {"description": "Demo video edit"}})
    Message.objects.update(created_at=timezone.now() - 183 * M)
    assert tick() == 1
    assert "Demo video" not in mail.outbox[0].subject + mail.outbox[0].body


def test_only_the_person_told_sees_it(w):
    tick()
    (alert,) = open_alerts()
    assert [a.id for a in stalled.actions(alert, w["owner"])] == ["open", "dismiss"]
    assert stalled.actions(alert, w["other"]) == []


def test_one_unreadable_turn_does_not_hide_the_rest(w, monkeypatch):
    other = Session.objects.create(agent=w["agent"], workspace=w["ws"], origin=Session.ORIGIN_RUNNER, title="Second",
                                   created_by=w["owner"])
    second = Turn.objects.create(
        chat_session=other, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="s", status=Turn.RUNNING,
        claimed_by=w["box"], claimed_at=timezone.now() - 100 * M)
    real = stalled.quiet_since
    monkeypatch.setattr(stalled, "quiet_since",
                        lambda t: 1 / 0 if t.pk == w["turn"].pk else real(t))
    tick()
    assert [a.subject_key for a in open_alerts()] == [f"turn:{second.pk}"]
