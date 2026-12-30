"""A person's email to an agent: its agent's `finished` lands on the session it ran in, and that session closes.

An email turn names two sessions: `chat_session`, the thread's anchor nobody reads (`harness.mail_anchor`), and
`canopy_session`, the work session its runner made. The mark and the turn-end settle both read the anchor, so an
answered email stayed on its sender's list as "your move" for a day.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.approvals import asker
from apps.approvals import services as approvals
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions import close_policy, control, housekeeping, ownership
from apps.canopy_sessions.models import Message, Session
from apps.harness import mail_anchor, routing, session_sync
from apps.harness.models import Runner, Turn, TurnAgentToken
from apps.harness.schemas.turns import TurnOut
from apps.harness.turn_close import close_turn
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from apps.workspaces.testing import a_user
from tests.fixtures.built_once import built_once
from tests.token_helpers import bearer_client

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _settle_on(settings):
    settings.SESSION_SETTLE_ENABLED = True

THREAD = "1a2c32b76bdb2426"
PROMPT = f"/ada:turn --thread {THREAD}"
#: That prompt as Claude Code writes it in the transcript.
AS_LOGGED = ("<command-message>ada:turn</command-message>\n<command-name>/ada:turn</command-name>\n"
             f"<command-args>--thread {THREAD}</command-args>")
HANDBACK = "/api/canopy-sessions/lineage/handback"


class World:
    pass


@built_once
def mail():
    w = World()
    w.jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    w.login = User.objects.create_user("ada", "ada@dimagi-ai.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=w.jj)
    WorkspaceMembership.objects.create(user=w.jj, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=w.login, workspace=ws, role=WorkspaceMembership.EDITOR)
    w.agent = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=w.jj, user=w.login)
    w.other = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=w.jj)
    w.box = Runner.objects.create(
        name="cloud-1", kind=Runner.CLOUD, workspace=ws, location=Runner.LOCAL, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), owner=w.jj, host="cloud-1", capabilities={"sessions": True})
    w.anchor = session_sync.email_thread_session(w.agent, THREAD, "a problem with machine setup")
    return w


def _turn(w, name="m1", *, mode="auto", **fields):
    return Turn.objects.create(**{**dict(
        chat_session=w.anchor, origin=Turn.ORIGIN_EMAIL, idempotency_key=name, prompt=PROMPT, status=Turn.RUNNING, turn_mode=mode,
        claimed_by=w.box, claimed_at=timezone.now(), initiator_kind="user", initiator_user=w.jj,
        origin_ref={"thread_id": THREAD}), **fields})


def _record(w, turn):
    return session_sync.record_session(w.agent, THREAD, runner=w.box, session_key="05c619da", title="Setup",
                                       turn=turn).session


def _say(w, turn, kind="finished"):
    c = Client()
    c.force_login(w.login)
    return c.post(HANDBACK, {"kind": kind, "turn_id": str(turn.pk)}, content_type="application/json")


def _reply(work, text="Live and sent."):
    at = work.messages.count()
    Message.objects.create(session=work, role=Message.USER, plaintext=AS_LOGGED, typed=True, turn_index=at)
    Message.objects.create(session=work, role=Message.ASSISTANT, plaintext=text, turn_index=at + 1)


def _verdict(w, session):
    c = Client()
    c.force_login(w.jj)
    [row] = [r for r in c.get("/api/canopy-sessions/", {"reply": "true"}).json() if r["id"] == str(session.pk)]
    return row["attention"]


def _end(capture, turn):
    with capture(execute=True):
        assert close_turn(turn, Turn.DONE, "done", from_states=[Turn.RUNNING])


def _status(session):
    session.refresh_from_db()
    return session.status


def test_an_answered_email_closes_when_the_turn_ends(mail, django_capture_on_commit_callbacks):
    turn = _turn(mail)
    work = _record(mail, turn)
    r = _say(mail, turn)
    assert r.status_code == 200, r.content
    assert r.json()["session_id"] == str(work.pk)
    work.refresh_from_db()
    mail.anchor.refresh_from_db()
    turn.refresh_from_db()
    assert (work.handback, mail.anchor.handback, turn.handback) == ("finished", "", "finished")

    _reply(work)
    assert _status(work) == Session.ACTIVE
    _end(django_capture_on_commit_callbacks, turn)
    assert _status(work) == Session.ARCHIVED and work.reap_state == ownership.SETTLED
    assert ownership.log_of(work)[-1]["reason"] == "answered by email, and its agent says it finished"
    # An archive sends no close signal: the anchor, never listed, follows on its own sweep.
    assert mail_anchor.sweep() == [mail.anchor.pk]


def test_new_mail_reopens_it_and_the_old_finished_does_not_close_it_again(mail, django_capture_on_commit_callbacks):
    first = _turn(mail)
    work = _record(mail, first)
    _say(mail, first)
    _reply(work)
    _end(django_capture_on_commit_callbacks, first)
    assert _status(work) == Session.ARCHIVED

    second = _turn(mail, "m2")
    assert _record(mail, second).pk == work.pk
    assert _status(work) == Session.ACTIVE
    assert _say(mail, second, "asks").status_code == 200
    _reply(work, "Which of the two boxes do you mean?")
    _end(django_capture_on_commit_callbacks, second)
    assert _status(work) == Session.ACTIVE
    # The settle of the first email says nothing of this one: its question is the person's to see.
    verdict = _verdict(mail, work)
    assert (verdict["move"], verdict["qualifier"]) == ("yours", "asks")


def test_a_session_its_person_reopened_stays_open_until_it_is_worked_in_again(mail, django_capture_on_commit_callbacks):
    first = _turn(mail)
    work = _record(mail, first)
    _say(mail, first)
    _reply(work)
    _end(django_capture_on_commit_callbacks, first)
    work.refresh_from_db()
    assert control.unarchive_session(work, user=mail.jj)
    assert housekeeping.settle_tick() == [] and _status(work) == Session.ACTIVE
    assert _verdict(mail, work)["move"] == "yours"

    second = _turn(mail, "m2")
    _record(mail, second)
    _say(mail, second)
    _reply(work)
    _end(django_capture_on_commit_callbacks, second)
    assert _status(work) == Session.ARCHIVED


def test_a_mark_before_the_session_is_known_is_told_to_try_again(mail):
    turn = _turn(mail)
    r = _say(mail, turn)
    assert r.status_code == 409, r.content
    mail.anchor.refresh_from_db()
    assert mail.anchor.handback == ""


def test_the_mark_never_lands_on_another_agents_session(mail):
    turn = _turn(mail)
    theirs = Session.objects.create(agent=mail.other, workspace=mail.other.workspace, title="hal's")
    Turn.objects.filter(pk=turn.pk).update(canopy_session=theirs)
    assert _say(mail, turn).status_code in (403, 404)
    theirs.refresh_from_db()
    assert theirs.handback == ""


def _chatted(w, work, turn):
    Turn.objects.create(chat_session=work, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="chat",
                        status=Turn.DONE, turn_mode="auto", claimed_by=w.box, initiator_kind="user",
                        initiator_user=w.jj, rides_turn=turn)
    Turn.objects.filter(idempotency_key="chat").update(created_at=turn.created_at - dt.timedelta(minutes=1))


def _child(w, work, turn):
    Session.objects.create(agent=w.other, workspace=work.workspace, title="child", parent_session=work,
                           ownership=ownership.MANAGED)


def _typed(w, work, turn):
    Message.objects.create(session=work, role=Message.USER, plaintext="also look at the other box", typed=True,
                           turn_index=50)
    Message.objects.create(session=work, role=Message.ASSISTANT, plaintext="Looked: it is fine.", turn_index=51)


def _more_mail(w, work, turn):
    _turn(w, "waiting", status=Turn.QUEUED, claimed_by=None, claimed_at=None)


def _keep_open(w, work, turn):
    Session.objects.filter(pk=work.pk).update(close_when_finished=False)


@pytest.mark.parametrize("said,words,mode,also", [
    ("", "Live and sent.", "auto", None),
    ("asks", "Live and sent.", "auto", None),
    ("finished", "Live and sent. Shall I roll it out everywhere?", "auto", None),
    ("finished", "The draft is ready.", "manual", None),
    ("finished", "Live and sent.", "auto", _chatted),
    ("finished", "Live and sent.", "auto", _typed),
    ("finished", "Live and sent.", "auto", _more_mail),
    ("finished", "Live and sent.", "auto", _child),
    ("finished", "Live and sent.", "auto", _keep_open),
], ids=["said-nothing", "asks", "finished-with-a-question", "manual", "person-chatted", "person-typed", "more-mail",
        "child-at-work", "set-open"])
def test_what_keeps_an_emailed_session_open(mail, django_capture_on_commit_callbacks, said, words, mode, also):
    turn = _turn(mail, mode=mode)
    work = _record(mail, turn)
    if said:
        assert _say(mail, turn, said).status_code == 200
    _reply(work, words)
    if also:
        also(mail, work, turn)
    _end(django_capture_on_commit_callbacks, turn)
    assert _status(work) == Session.ACTIVE
    [row] = housekeeping.settle(dry_run=False, session_ids=[work.pk])
    assert row.action in (housekeeping.SKIPPED, housekeeping.LEFT_OPEN) and _status(work) == Session.ACTIVE


def test_mail_with_no_thread_id_closes_whatever_else_is_running(mail, django_capture_on_commit_callbacks):
    turn = _turn(mail)
    work = _record(mail, turn)
    _say(mail, turn)
    _reply(work)
    Turn.objects.filter(pk=turn.pk).update(chat_session=None, agent=mail.agent)
    Turn.objects.create(agent=mail.other, origin=Turn.ORIGIN_API, idempotency_key="unrelated", status=Turn.RUNNING)
    turn = Turn.objects.get(pk=turn.pk)
    _end(django_capture_on_commit_callbacks, turn)
    assert _status(work) == Session.ARCHIVED


@pytest.mark.parametrize("line,prompt,same", [
    (AS_LOGGED, PROMPT, True),
    ("<command-name>/ada:turn</command-name>", "/ada:turn", True),
    ("<command-name>/ada:turn</command-name>\n<command-args>Read the mail</command-args>",
     "/ada:turn\n\nRead the  mail", True),
    (AS_LOGGED + " and look at the other box", PROMPT, False),
    ("look at the other box", PROMPT, False),
])
def test_a_logged_command_is_known_as_the_prompt_that_was_sent(line, prompt, same):
    assert (close_policy._prompt_of(line) == close_policy._prompt_of(prompt)) is same


def test_a_mail_turn_names_and_links_the_session_it_ran_in(mail):
    turn = _turn(mail)
    work = _record(mail, turn)
    turn.refresh_from_db()
    assert (turn.home_session, turn.home_session_id) == (work, work.pk)
    assert TurnOut.resolve_canopy_session_id(turn) == work.pk
    assert TurnOut.resolve_canopy_session_url(turn).endswith(f"/w/w1/sessions/{work.pk}")


# -- what comes back to an email's work --------------------------------------------------------

def _file(w, turn):
    """An approval request filed from inside `turn`, with the login canopy gave it."""
    a_user("newcomer@dimagi.com")
    raw, token = PersonalToken.create_for_user(user=w.login, label="turn")
    TurnAgentToken.objects.create(turn=turn, token=token, runner=w.box)
    r = bearer_client(raw).post("/api/approvals/", {
        "kind": "workspace.member.add", "params": {"workspace": "w1", "email": "newcomer@dimagi.com", "role": "editor"}},
        content_type="application/json")
    assert r.status_code == 201, r.content
    return ApprovalRequest.objects.get(pk=r.json()["id"])


def test_an_approval_asked_for_in_an_email_is_told_where_its_work_is(mail, django_capture_on_commit_callbacks):
    turn = _turn(mail)
    work = _record(mail, turn)
    req = _file(mail, turn)
    assert req.session == work
    with django_capture_on_commit_callbacks(execute=True):
        approvals.decide(req.pk, mail.jj, "approve")
    told = Turn.objects.get(initiator_via=asker.VIA)
    assert told.chat_session_id == work.pk and told.origin_ref["thread_key"] == THREAD
    assert THREAD in told.prompt and "reply on that thread" in told.prompt
    # Decided while the mail is still being answered: it waits, and never starts beside it.
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    assert routing.blocking_turn(told) == turn
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert routing.blocking_turn(told) is None


def test_the_thread_keeps_what_its_person_could_not_be_told_in_the_work_session(mail):
    """A sender who is no admin of the agent only reads the work session, so nothing may be said there in their name."""
    editor = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=editor, workspace_id="w1", role=WorkspaceMembership.EDITOR)
    turn = _turn(mail, initiator_user=editor)
    work = _record(mail, turn)
    turn.refresh_from_db()
    assert turn.home_session == work and mail_anchor.answers_in(turn) == mail.anchor
    turn.initiator_user = mail.jj
    assert mail_anchor.answers_in(turn) == work
