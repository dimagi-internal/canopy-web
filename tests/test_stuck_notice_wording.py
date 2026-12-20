"""What a stuck-message notice says (apps/push/stuck.py), and when it says nothing.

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
from apps.canopy_sessions import faults, feed
from apps.canopy_sessions.models import Session
from apps.harness import claim_reach
from apps.harness.models import FailureInvestigation, Runner, RunnerAssignment, Turn
from apps.push import stuck
from apps.workspaces.models import WorkspaceMembership
from tests import test_stuck_notices as base

pytestmark = pytest.mark.django_db
M = dt.timedelta(minutes=1)
w = base.w   # the shared world: a workspace, an agent, its cloud box
_mail, _over = base._mail, base._over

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
    stuck.notify_stuck()
    subject, body = _body()
    assert subject == "Canopy: Waiting 15+ min: Trellis hasn't started on your message “Runner set up”"
    assert re.search(r"You sent your message “Runner set up” to Trellis at \d\d:\d\d UTC on \w{3} \d\d \w{3}\.", body)
    _order(body, "You sent", "Why:", "Who is on it:", "What you need to do:", "Open the session:")
    assert "investigation" not in body   # none holds it: no link to one


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST, Turn.MISSED, Turn.CANCELLED])
def test_an_ended_notice_says_when_it_ended_and_uses_no_jargon(w, status):
    _over(w, status, result_note="")
    stuck.notify_stuck()
    subject, body = _body()
    _order(body, "You sent", "Who is on it:", "What you need to do:", "Open the session:")
    assert re.search(r"at \d\d:\d\d UTC on", body.split("\n")[1].split(". ", 1)[1])   # when it ended, too
    assert not JARGON.search(_plain(subject + body.split("Open the session:")[0])), body


def test_the_waiting_notice_uses_no_jargon(w):
    _mail(w)
    stuck.notify_stuck()
    subject, body = _body()
    assert not JARGON.search(_plain(subject + body.split("Open the session:")[0])), body


# --- who is on it: the session's own verdict ------------------------------------

def test_an_investigation_holding_it_is_named_with_its_page_and_agrees_with_the_marker(w, ada):
    turn = _over(w, Turn.FAILED, result_note="exit 1")
    inv = _investigation(w, turn)
    stuck.notify_stuck()
    _subject, body = _body()
    delayed = feed.move_of(feed.facts_for(w["anchor"], viewer=w["jj"]))["delayed"]
    assert delayed == {"kind": "failed", "why": "last turn failed", "handled_by": "Ada", "investigation_id": inv.pk}
    assert "Who is on it: Ada is looking into why it failed." in body
    assert "What you need to do: Nothing, to get the problem fixed: Ada is on it." in body
    assert f"See the investigation: http://localhost:8000/w/dimagi/investigations/{inv.pk}" in body


def test_the_push_says_who_is_on_it_and_what_to_do_never_the_error(w, ada, monkeypatch):
    bodies = []
    monkeypatch.setattr(stuck, "send_to_user", lambda user, title, body, url, **kw: bodies.append((body, url)) or 1)
    turn = _over(w, Turn.FAILED, result_note="secret stack trace")
    _investigation(w, turn)
    stuck.notify_stuck()
    ((body, url),) = bodies
    assert "Ada is looking into why it failed." in body and "Ada is on it" in body
    assert "secret stack trace" not in body
    assert url == f"/w/dimagi/sessions/{w['anchor'].pk}"


def test_a_person_holding_the_investigation_is_named(w, ada):
    turn = _over(w, Turn.FAILED)
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw", first_name="Bo")
    _investigation(w, turn, status=FailureInvestigation.ESCALATED, handler=bo)
    stuck.notify_stuck()
    assert "Who is on it: Bo is looking into why it failed." in _body()[1]


def test_nobody_on_it_is_said_plainly(w):
    _over(w, Turn.FAILED)
    stuck.notify_stuck()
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
    stuck.notify_stuck()
    body = _body()[1]
    assert "Why: Your computer jj-laptop is offline." in body
    assert "Who is on it: Only you can fix this: it is waiting for your own computer." in body
    assert "What you need to do: Turn on jj-laptop and make sure Canopy is running on it" in body


def test_waiting_on_your_own_paused_laptop_says_to_unpause_it(w, laptop):
    Runner.objects.filter(pk=laptop.pk).update(status=Runner.ONLINE, paused=True, last_heartbeat_at=timezone.now())
    _mail(w)
    stuck.notify_stuck()
    assert "What you need to do: Unpause jj-laptop in Canopy" in _body()[1]


def test_someone_elses_offline_computer_is_theirs_to_fix_not_yours(w, monkeypatch):
    bo = User.objects.create_user("bo", "bo@dimagi.com", "pw", first_name="Bo")
    box = Runner.objects.create(name="bo-laptop", kind=Runner.LOCAL, owner=bo, workspace=w["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now() - 90 * M)
    monkeypatch.setattr(stuck.claim_reach, "turn_reach",
                        lambda turn: claim_reach.Reach(kind=claim_reach.OFFLINE, runners=[box]))
    _mail(w)
    stuck.notify_stuck()
    body = _body()[1]
    assert "Who is on it: Not you: only Bo, who owns it, can bring it back." in body
    assert "What you need to do: Nothing" in body


def test_your_own_text_in_the_prompt_box_is_yours_to_clear(w, monkeypatch):
    monkeypatch.setattr(stuck, "_verdict", lambda turn, now: {"move": "yours", "blocking": True,
                                                               "why": feed.PROMPT_HELD, "delayed": None})
    _mail(w)
    stuck.notify_stuck()
    assert "What you need to do: Open the session and send or clear the text in its prompt box." in _body()[1]


# --- one fault, one notice ----------------------------------------------------------

def test_one_down_computer_is_one_notice_however_many_conversations_wait_on_it(w, laptop):
    _mail(w)
    assert stuck.notify_stuck() == 1
    other = Session.objects.create(agent=w["agent"], workspace=w["ws"], origin=Session.ORIGIN_RUNNER, title="Other")
    _mail(w, key="other", chat_session=other, origin_ref={"subject": "Other"})
    assert stuck.notify_stuck() == 0
    assert len(mail.outbox) == 1


def test_no_notice_while_canopy_is_about_to_retry_it(w, monkeypatch):
    _over(w, Turn.FAILED)
    monkeypatch.setattr(stuck, "_verdict", lambda turn, now: {"move": "working", "delayed": {
        "kind": "failed", "why": "last turn failed", "handled_by": "canopy", "investigation_id": None}})
    monkeypatch.setattr(faults, "retry_plan", lambda *a, **k: "retried")
    assert stuck.notify_stuck() == 0
    assert mail.outbox == []


def test_no_notice_once_the_retry_landed(w):
    turn = _over(w, Turn.FAILED, origin_ref={"subject": "Runner set up", faults.RETRIED: "retried"})
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, finished_at=None, claimed_at=timezone.now())
    assert stuck.notify_stuck() == 0


def test_a_retry_that_failed_too_says_canopy_already_tried_again(w):
    _over(w, Turn.FAILED, origin_ref={"subject": "Runner set up", faults.RETRIED: "retried"})
    stuck.notify_stuck()
    assert "Canopy already tried it again once by itself, and that try did not finish either." in _body()[1]


def test_a_failed_web_chat_is_told_unless_its_chat_already_pushed_it(w, monkeypatch):
    first = _over(w, Turn.FAILED, origin=Turn.ORIGIN_CANOPY_WEB_CHAT)
    assert stuck.notify_stuck() == 1
    mail.outbox.clear()
    first.delete()
    monkeypatch.setattr(stuck, "PER_CONVERSATION", dt.timedelta(0))
    Session.objects.filter(pk=w["anchor"].pk).update(notify_every_completion=True)
    _over(w, Turn.FAILED, key="again", origin=Turn.ORIGIN_CANOPY_WEB_CHAT)
    assert stuck.notify_stuck() == 0


def test_a_message_no_computer_can_ever_run_says_who_can_fix_its_setup(w):
    RunnerAssignment.objects.filter(agent=w["agent"]).delete()
    Runner.objects.filter(pk=w["box"].pk).update(status=Runner.RETIRED)
    _mail(w)
    stuck.notify_stuck()
    body = _body()[1]
    assert "Why: Trellis has no computer set up that can run it." in body
    assert "starts by itself once a computer takes it" not in body   # it will not, until someone fixes it
    assert "You own Trellis, so this one is yours" in body
