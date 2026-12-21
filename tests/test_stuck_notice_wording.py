"""What a stuck-message alert says (apps/harness/alerts/stuck_message.py), and when it says nothing.

Each notice answers, in this order and in plain words: what happened (which message, which
session, when); who is on it — the session's own `delayed` verdict, so the notice and the
/ide marker never disagree; what the person needs to do (usually nothing); and where to
look (the session, and the investigation page when one holds it). One fault is one notice:
none while canopy is about to retry it, none once the retry landed, one per down computer.
"""
from __future__ import annotations

import datetime as dt
import re

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.canopy_sessions import faults, feed
from apps.canopy_sessions.models import Session
from apps.harness import claim_reach
from apps.harness.models import FailureInvestigation, Runner, RunnerAssignment, Turn
from apps.harness.alerts import stuck_message as stuck
from apps.workspaces.models import WorkspaceMembership
from tests import test_stuck_notices as base

pytestmark = pytest.mark.django_db
M = dt.timedelta(minutes=1)
w = base.w   # the shared world: a workspace, an agent, its cloud box
_mail, _over, base_tick = base._mail, base._over, base.tick

#: Words of canopy's own plumbing that a person should never have to read.
JARGON = re.compile(r"\b(turns?|claim(ed|s)?|binding|parked|heartbeat|runner)\b", re.IGNORECASE)


def _body():
    (sent,) = mail.outbox
    return sent.subject, sent.body


def _plain(text: str) -> str:
    """`text` without the fixture's own message title, which happens to say "Runner"."""
    return text.replace("Runner set up", "")


def _order(body: str, *parts: str) -> None:
    at = [body.index(p) for p in parts]
    assert at == sorted(at), parts


@pytest.fixture
def ada(w, settings):
    settings.CANOPY_AUTO_DEBUG, settings.CANOPY_AUTO_DEBUG_AGENT = True, "ada"
    login = User.objects.create_user("ada", "ada@dimagi-ai.com", "pw")
    WorkspaceMembership.objects.create(user=login, workspace=w["ws"], role=WorkspaceMembership.EDITOR)
    return Agent.objects.create(slug="ada", name="Ada", workspace=w["ws"], owner=w["jj"], user=login)


def _investigation(w, turn, **fields):
    now = timezone.now()
    return FailureInvestigation.objects.create(
        workspace=w["ws"], fingerprint=f"fp-{turn.pk}", first_seen=now, last_seen=now,
        turn_ids=[str(turn.pk)], **fields)


# --- the four answers, in order ---------------------------------------------------

def test_a_waiting_notice_says_what_who_what_to_do_and_where(w):
    _mail(w)
    base_tick()
    subject, body = _body()
    assert subject == "Canopy: Waiting 15+ min: Trellis hasn't started on your message “Runner set up”"
    assert re.search(r"You sent your message “Runner set up” to Trellis at \d\d:\d\d UTC on \w{3} \d\d \w{3}\.", body)
    _order(body, "You sent", "Why:", "Who is on it:", "What you need to do:", "Open it:")
    assert "investigation" not in body   # none holds it: no link to one


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST, Turn.MISSED, Turn.CANCELLED])
def test_an_ended_notice_says_when_it_ended_and_uses_no_jargon(w, status):
    _over(w, status, result_note="")
    base_tick()
    subject, body = _body()
    _order(body, "You sent", "Who is on it:", "What you need to do:", "Open it:")
    sent = next(line for line in body.split("\n") if line.startswith("You sent"))
    assert re.search(r"at \d\d:\d\d UTC on", sent.split(". ", 1)[1])   # when it ended, too
    assert not JARGON.search(_plain(subject + body.split("Open it:")[0])), body


def test_the_waiting_notice_uses_no_jargon(w):
    _mail(w)
    base_tick()
    subject, body = _body()
    assert not JARGON.search(_plain(subject + body.split("Open it:")[0])), body


# --- who is on it: the session's own verdict ------------------------------------

def test_an_investigation_holding_it_is_named_with_its_page_and_agrees_with_the_marker(w, ada):
    turn = _over(w, Turn.FAILED, result_note="exit 1")
    inv = _investigation(w, turn)
    base_tick()
    _subject, body = _body()
    delayed = feed.move_of(feed.facts_for(w["anchor"], viewer=w["jj"]))["delayed"]
    assert delayed == {"kind": "failed", "why": "last turn failed", "handled_by": "Ada", "investigation_id": inv.pk}
    assert "Who is on it: Ada is looking into why it failed." in body
    assert "What you need to do: Nothing, to get the problem fixed: Ada is on it." in body
    assert f"See the investigation: http://localhost:8000/w/dimagi/investigations/{inv.pk}" in body


def test_the_push_says_who_is_on_it_and_what_to_do_never_the_error(w, ada, monkeypatch):
    bodies = []
    monkeypatch.setattr(alerts, "send_to_user", lambda user, title, body, url, **kw: bodies.append((body, url)) or 1)
    turn = _over(w, Turn.FAILED, result_note="secret stack trace")
    _investigation(w, turn)
    base_tick()
    ((body, url),) = bodies
    assert "Ada is looking into why it failed." in body and "Ada is on it" in body
    assert "secret stack trace" not in body
    assert url == f"/w/dimagi/sessions/{w['anchor'].pk}"


def test_a_person_holding_the_investigation_is_named(w, ada):
    turn = _over(w, Turn.FAILED)
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw", first_name="Bo")
    _investigation(w, turn, status=FailureInvestigation.ESCALATED, handler=bo)
    base_tick()
    to_bo, to_jj = sorted(mail.outbox, key=lambda m: m.to != ["bo@dimagi.com"])
    assert to_bo.to == ["bo@dimagi.com"]   # handed to Bo: the framework's one hand-off notice
    assert to_jj.to == ["jj@dimagi.com"]
    # Assigned to Bo is all canopy knows: it never says Bo has started.
    assert "Who is on it: Canopy could not settle it by itself and passed it to Bo." in to_jj.body
    assert "looking into" not in to_jj.body and "Bo is on it" not in to_jj.body


def test_the_sender_it_was_assigned_to_is_not_told_they_are_already_on_it(w, ada):
    """Investigation 40: the owner was mailed that they were "looking into why it failed"."""
    turn = _over(w, Turn.FAILED)
    _investigation(w, turn, status=FailureInvestigation.ESCALATED, handler=w["jj"], ask="Look at the box.")
    base_tick()
    body = next(m.body for m in mail.outbox if "Who is on it:" in m.body)
    assert "Who is on it: No one is looking into it right now." in body and "it is assigned to you" in body
    assert "is looking into why" not in body and "is on it." not in body


def test_a_message_cut_off_mid_work_is_not_called_unanswered(w):
    turn = _over(w, Turn.FAILED)
    turn.events.create(seq=1, kind="tool_start", payload={"name": "Bash"})
    base_tick()
    body = _body()[1]
    assert "after Trellis had started working on it" in body and "before Trellis answered" not in body
    assert "part of it may be done" in body and "send it again" not in body


def test_nobody_on_it_is_said_plainly(w):
    _over(w, Turn.FAILED)
    base_tick()
    body = _body()[1]
    assert "Who is on it: No one is looking into it yet." in body
    assert "if you still need one, send it again" in body


# --- the fix is the person's own -------------------------------------------------

@pytest.fixture
def laptop(w):
    RunnerAssignment.objects.filter(agent=w["agent"]).delete()
    box = Runner.objects.create(name="jj-laptop", kind=Runner.LOCAL, owner=w["jj"], workspace=w["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now() - 90 * M,
                                capabilities={"sessions": True})
    RunnerAssignment.objects.create(agent=w["agent"], runner=box, rank=0)
    return box


def test_waiting_on_your_own_offline_laptop_says_exactly_what_to_do(w, laptop):
    _mail(w)
    base_tick()
    body = _body()[1]
    assert "Why: Your computer jj-laptop is offline." in body
    assert "Who is on it: Only you can fix this: it is waiting for your own computer." in body
    assert "What you need to do: Turn on jj-laptop and make sure Canopy is running on it" in body


def test_waiting_on_your_own_paused_laptop_says_to_unpause_it(w, laptop):
    Runner.objects.filter(pk=laptop.pk).update(status=Runner.ONLINE, paused=True, last_heartbeat_at=timezone.now())
    _mail(w)
    base_tick()
    assert "What you need to do: Unpause jj-laptop in Canopy" in _body()[1]


def test_someone_elses_offline_computer_is_theirs_to_fix_not_yours(w, monkeypatch):
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw", first_name="Bo")
    box = Runner.objects.create(name="bo-laptop", kind=Runner.LOCAL, owner=bo, workspace=w["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now() - 90 * M)
    monkeypatch.setattr(stuck.claim_reach, "turn_reach",
                        lambda turn: claim_reach.Reach(kind=claim_reach.OFFLINE, runners=[box]))
    _mail(w)
    base_tick()
    body = _body()[1]
    assert "Who is on it: Not you: only Bo, who owns it, can bring it back." in body
    assert "What you need to do: Nothing" in body


def test_your_own_text_in_the_prompt_box_is_yours_to_clear(w, monkeypatch):
    monkeypatch.setattr(stuck, "_verdict", lambda turn, now: {"move": "yours", "blocking": True,
                                                               "why": feed.PROMPT_HELD, "delayed": None})
    _mail(w)
    base_tick()
    assert "What you need to do: Open the session and send or clear the text in its prompt box." in _body()[1]


# --- one fault, one notice ----------------------------------------------------------

def test_one_down_computer_is_one_notice_however_many_conversations_wait_on_it(w, laptop):
    _mail(w)
    assert base_tick() == 1
    other = Session.objects.create(agent=w["agent"], workspace=w["ws"], origin=Session.ORIGIN_RUNNER, title="Other")
    _mail(w, key="other", chat_session=other, origin_ref={"subject": "Other"})
    assert base_tick() == 0
    assert len(mail.outbox) == 1


def test_no_notice_while_canopy_is_about_to_retry_it(w, monkeypatch):
    _over(w, Turn.FAILED)
    monkeypatch.setattr(stuck, "_verdict", lambda turn, now: {"move": "working", "delayed": {
        "kind": "failed", "why": "last turn failed", "handled_by": "canopy", "investigation_id": None}})
    monkeypatch.setattr(faults, "retry_plan", lambda *a, **k: "retried")
    assert base_tick() == 0
    assert mail.outbox == []


def test_no_notice_once_the_retry_landed(w):
    turn = _over(w, Turn.FAILED, origin_ref={"subject": "Runner set up", faults.RETRIED: "retried"})
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, finished_at=None, claimed_at=timezone.now())
    assert base_tick() == 0


def test_a_retry_that_failed_too_says_canopy_already_tried_again(w):
    _over(w, Turn.FAILED, origin_ref={"subject": "Runner set up", faults.RETRIED: "retried"})
    base_tick()
    assert "Canopy already tried it again once by itself, and that try did not finish either." in _body()[1]


def test_a_failed_web_chat_is_told_unless_its_chat_already_pushed_it(w, monkeypatch):
    first = _over(w, Turn.FAILED, origin=Turn.ORIGIN_CANOPY_WEB_CHAT)
    assert base_tick() == 1
    mail.outbox.clear()
    first.delete()
    Session.objects.filter(pk=w["anchor"].pk).update(notify_every_completion=True)
    _over(w, Turn.FAILED, key="again", origin=Turn.ORIGIN_CANOPY_WEB_CHAT)
    assert base_tick() == 0


def test_a_message_no_computer_can_ever_run_says_who_can_fix_its_setup(w):
    RunnerAssignment.objects.filter(agent=w["agent"]).delete()
    Runner.objects.filter(pk=w["box"].pk).update(status=Runner.RETIRED)
    _mail(w)
    base_tick()
    body = _body()[1]
    assert "Why: Trellis has no computer set up that can run it." in body
    assert "starts by itself once a computer takes it" not in body   # it will not, until someone fixes it
    assert "You own Trellis, so this one is yours" in body


# --- one alert per fault: an investigation's alert is the message's alert --------------

def test_a_message_an_investigation_holds_is_one_alert_its_turn_failure_which_informs_the_sender(w, ada):
    turn = _over(w, Turn.FAILED, result_note="exit 1")
    inv = _investigation(w, turn)
    assert base_tick() == 1
    assert not Alert.objects.filter(kind=stuck.KIND).exists()   # no second alert
    (alert,) = Alert.objects.filter(kind="turn_failure")
    assert alert.handler_agent_id == ada.pk   # the fleet has it
    (told,) = alert.events.filter(kind="notified")
    assert told.payload["to"] == [w["jj"].pk] and told.payload["informed"] == f"turn:{turn.pk}:{w['jj'].pk}"
    assert f"/w/dimagi/investigations/{inv.pk}" in mail.outbox[0].body
    assert base_tick() == 0   # told once


def test_when_the_fix_is_the_senders_the_alert_is_handed_to_them(w, laptop):
    _mail(w)
    assert base_tick() == 1
    (alert,) = Alert.objects.filter(kind=stuck.KIND, status=Alert.OPEN)
    assert alert.handler_user_id == w["jj"].pk
    assert alert.subject_key == f"computer:jj-laptop:{w['jj'].pk}"
    assert alert.events.filter(kind="assigned").exists() and alert.events.filter(kind="notified").exists()
