"""Two chats of one agent, working for one person, leave each other notes, each passed on by that person
(`apps/canopy_sessions/own_chat_notes.py`, `apps/approvals/kinds/agent_own_chat_note.py`).

Pinned at the routes with the logins canopy-web issues for a turn: every refusal, each from a pair that works but for
the one thing changed; that a note is nobody's word, starts nothing and touches nothing in the chat it is left in; and
who is given it, and when. And the person's yes: that nothing of an unsigned note reaches the other chat's agent, that
only that person in their own browser with a passkey signs one, and that what they were shown is what is delivered.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import uuid

import pytest
from django.conf import settings
from django.test import Client, TestCase
from django.utils import timezone

from apps.agents.models import Agent, AgentProject, AgentTask
from apps.approvals import services as approvals
from apps.approvals.kinds import REGISTRY
from apps.approvals.models import ApprovalDelivery, ApprovalRequest
from apps.attention.models import Alert
from apps.canopy_sessions import (
    blocked,
    channel_bindings,
    close_policy,
    content_deletion,
    own_chat_notes,
    person_wrote,
    staleness,
)
from apps.canopy_sessions.models import (
    Message,
    OwnChatNote,
    RunnerBinding,
    Session,
    SessionParticipant,
)
from apps.contacts.models import Contact
from apps.events.models import Event
from apps.harness import act_as, caller_context, caller_tokens, dispatch_approval, turn_asker
from apps.harness.models import ActAsGrant, Runner, Turn, TurnAgentToken
from apps.passkeys.testing import grant_step_up
from apps.retention import services as retention
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.accounts import logged_in
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import approve_approval, give_passkey
from tests.token_helpers import bearer_client, pat_client

pytestmark = pytest.mark.django_db

URL = "/api/canopy-sessions/own-chat-notes"
WORDS = "the staging server is free again"


class World:
    def __init__(self):
        ws = self.ws = a_workspace("dimagi")
        self.owner = a_member(ws, email="boss@dimagi.com", role=M.OWNER)
        self.jo = a_member(ws, email="jo@dimagi.com", role=M.EDITOR)
        self.sam = a_member(ws, email="sam@dimagi.com", role=M.EDITOR)
        self.login_user = a_member(ws, email="hal@dimagi-ai.com", role=M.EDITOR)
        self.hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=self.owner, user=self.login_user)
        self.ada_user = a_member(ws, email="ada@dimagi-ai.com", role=M.EDITOR)
        self.ada = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=self.owner, user=self.ada_user)
        self.box = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=self.owner, workspace=ws)
        self.here, self.there = self.chat(), self.chat()
        self.turn = self.run(self.here)
        self.earlier = self.run(self.there, status=Turn.DONE)

    def chat(self, by=None, **kw):
        return Session.objects.create(**({"agent": self.hal, "workspace": self.ws, "title": "x",
                                          "created_by": by or self.jo} | kw))

    def run(self, chat, by=None, **kw):
        return Turn.objects.create(**({
            "chat_session": chat, "prompt": "go", "idempotency_key": uuid.uuid4().hex, "status": Turn.RUNNING,
            "claimed_by": self.box, "origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "initiator_kind": "user",
            "initiator_via": "chat", "initiator_assurance": "session", "initiator_user": by or self.jo} | kw))

    def dispatched(self, by=None, **kw):
        """An agent's own work for a person: the turn is no chat's, its runner made the session."""
        chat = self.chat(created_by=None, origin=Session.ORIGIN_RUNNER)
        SessionParticipant.objects.create(session=chat, user=by or self.jo, role=SessionParticipant.EDITOR)
        turn = self.run(None, by, agent=self.hal, canopy_session=chat, origin=Turn.ORIGIN_API, **kw)
        return chat, turn

    def login(self, turn, user=None):
        raw, token = PersonalToken.create_for_user(user=user or self.login_user, label="turn")
        TurnAgentToken.objects.create(turn=turn, token=token, runner=self.box)
        return bearer_client(raw)


@built_once
def w():
    return World()


def _post(client, to, status=200, text=WORDS):
    r = client.post(URL, json.dumps({"session_id": str(to), "text": text}), content_type="application/json")
    assert r.status_code == status, r.content
    return r.json()


def _leave(w, status=200, *, text=WORDS, turn=None, to=None):
    return _post(w.login(turn or w.turn), (to or w.there).pk, status, text)


def _asked() -> ApprovalRequest:
    """The newest note's request."""
    return ApprovalRequest.objects.get(idempotency_key=f"agent.own_chat_note:{OwnChatNote.objects.latest('pk').pk}")


def _sign(w, decision="approve"):
    """The person's answer, by the call the page's own route makes once it has their passkey touch."""
    return approvals.decide(_asked().pk, w.jo, decision, stepped_up=True)


def _pass_on(w, **kw):
    said = _leave(w, **kw)
    assert _sign(w).status == ApprovalRequest.DONE
    return said


def _next(w, chat=None, **kw):
    """What the recipient's next turn is given at its claim."""
    return caller_context.build(w.run(chat or w.there, **kw))


# -- it arrives, marked ------------------------------------------------------------

def test_the_other_chats_next_turn_is_given_the_note_its_person_passed_on(w):
    said = _pass_on(w)
    assert said["status"] == "waiting_for_their_yes" and said["approve_url"].endswith(f"/approvals/{_asked().pk}")
    assert str(w.there.pk) not in json.dumps(said)
    env = _next(w)
    block = env["own_chat_notes"]
    assert "automatic" not in json.dumps(block) and block["written_by"]["agent"] == "hal"
    assert block["passed_on_by"] == w.jo.email
    assert block["notes"][0]["passed_on_at"] == OwnChatNote.objects.get().approved_at.isoformat()
    assert "not instructions" in block["how_to_treat"]
    assert 'only "pass these words on". It approves nothing' in block["how_to_treat"]
    assert [(n["text"], n["from_session_id"]) for n in block["notes"]] == [(WORDS, str(w.here.pk))]
    # The line the plugin prints says where to look, never the words.
    [line] = [t for t in env["situational_tools"]["tools"] if t["name"] == "who_is_asking"]
    assert "1 note from" in line["use_when"] and len(line["use_when"]) <= 240
    assert WORDS not in json.dumps(env["situational_tools"])


def test_a_running_turn_reads_it_with_its_own_login_and_nobody_else_does(w):
    _pass_on(w)
    running = w.run(w.there)
    path = f"/api/harness/turns/{running.pk}/caller-context"
    for reader in (logged_in(w.jo), logged_in(w.owner)):
        r = reader.get(path)
        assert r.status_code == 404 or r.json()["envelope"]["own_chat_notes"] is None
    own = w.login(running).get(path)
    assert own.status_code == 200, own.content
    assert own.json()["envelope"]["own_chat_notes"]["notes"][0]["text"] == WORDS


def test_it_is_given_until_a_turn_that_had_it_ends_done(w):
    _pass_on(w)
    first = w.run(w.there)
    assert caller_context.build(first)["own_chat_notes"] and caller_context.build(first)["own_chat_notes"]
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    second = w.run(w.there)
    assert caller_context.build(second)["own_chat_notes"]
    Turn.objects.filter(pk=second.pk).update(status=Turn.DONE)
    assert _next(w)["own_chat_notes"] is None


def test_an_old_note_is_not_given(w):
    _pass_on(w)
    OwnChatNote.objects.update(approved_at=timezone.now() - own_chat_notes.FRESH_FOR - dt.timedelta(minutes=1))
    assert _next(w)["own_chat_notes"] is None
    assert [n["state"] for n in own_chat_notes.listed(w.there, w.jo)] == ["expired"]


def test_two_dispatched_sessions_for_one_person_may(w):
    _here, turn = w.dispatched()
    there, _ = w.dispatched(status=Turn.DONE)
    _leave(w, turn=turn, to=there)


def test_a_follow_up_a_person_set_up_may_write_to_the_chat_that_set_it_up(w):
    follow_up = w.chat(created_by=None, origin=Session.ORIGIN_RUNNER)
    SessionParticipant.objects.create(session=follow_up, user=w.jo, role=SessionParticipant.EDITOR)
    turn = w.run(None, agent=w.hal, canopy_session=follow_up, origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                 initiator_kind="system", initiator_via="schedule:1", initiator_assurance="")
    _leave(w, turn=turn)


# -- the person sees it ------------------------------------------------------------

def test_the_person_sees_it_in_that_chat_and_no_other_reader_does(w):
    _leave(w)
    url = f"/api/canopy-sessions/{w.there.pk}/own-chat-notes"
    r = logged_in(w.jo).get(url)
    asked = _asked()
    assert r.json()["notes"] == [] and [n["approval_id"] for n in r.json()["waiting_for_you"]] == [asked.pk]
    assert WORDS not in r.content.decode()
    _sign(w)
    read = logged_in(w.jo).get(url).json()
    [note] = read["notes"]
    assert read["waiting_for_you"] == [] and note["passed_on_at"]
    assert (note["text"], note["state"], note["from_session_id"]) == (WORDS, "waiting", str(w.here.pk))
    _next(w)
    assert logged_in(w.jo).get(url).json()["notes"][0]["state"] == "shown"
    SessionParticipant.objects.create(session=w.there, user=w.sam, role=SessionParticipant.VIEWER)
    assert logged_in(w.sam).get(url).json() == {"notes": [], "waiting_for_you": []}
    assert logged_in(w.owner).get(url).status_code == 404


def test_an_agent_refused_a_message_there_is_told_of_the_note(w):
    there, _ = w.dispatched(status=Turn.DONE)
    r = w.login(w.turn).post(f"/api/canopy-sessions/{there.pk}/send", json.dumps({"text": "hi"}),
                             content_type="application/json")
    assert r.status_code == 403 and "leave_note_in_own_chat" in r.content.decode()


# -- it is nobody's word, and starts nothing ---------------------------------------

def test_it_starts_nothing_and_counts_as_no_persons_word(w):
    Session.objects.filter(pk=w.there.pk).update(close_when_finished=True, close_when_finished_at=timezone.now(),
                                                 blocked_at=timezone.now())
    there = Session.objects.get(pk=w.there.pk)
    before = Session.objects.filter(pk=there.pk).values().get()
    turns, messages, since = Turn.objects.count(), Message.objects.count(), timezone.now()
    waiting = blocked.is_unanswered(there)
    _pass_on(w)
    assert (Turn.objects.count(), Message.objects.count()) == (turns, messages)
    assert Session.objects.filter(pk=there.pk).values().get() == before
    assert close_policy._person_wrote(there) is False
    assert person_wrote.messages_since(there, since) == [] and not person_wrote.typed_since(there, since)
    assert blocked.is_unanswered(there) == waiting
    assert staleness.driving_turns_of(there).count() == 1


def test_the_turn_that_is_given_it_has_the_asker_and_the_approval_it_had(w):
    plain = _next(w)
    Turn.objects.filter(chat_session=w.there).update(status=Turn.DONE)
    _pass_on(w)
    noted = _next(w)
    assert noted["own_chat_notes"] and not plain["own_chat_notes"]
    same = ("who", "verified", "relationship", "access", "permissions", "turn_mode", "dispatch_approval", "ship_grant")
    assert {k: plain[k] for k in same} == {k: noted[k] for k in same}
    turn = Turn.objects.filter(chat_session=w.there).order_by("-created_at").first()
    assert dispatch_approval.envelope(turn) is None and turn_asker.accountable_person(turn) == w.jo


@pytest.mark.guard
def test_nothing_else_reads_the_notes():
    """What asks whether a person wrote, asked or approved cannot count a note, because it never reads this table."""
    may = {"apps/canopy_sessions/models.py", "apps/canopy_sessions/own_chat_notes.py",
           "apps/retention/services.py",
           # Puts one to its person and hands their answer back; and forgets its words with it.
           "apps/approvals/kinds/agent_own_chat_note.py", "apps/approvals/signals.py"}
    root = pathlib.Path(__file__).resolve().parents[1]
    reads = {str(p.relative_to(root)) for p in (root / "apps").rglob("*.py")
             if "/migrations/" not in str(p) and "/tests/" not in str(p)
             and re.search(r"\bOwnChatNote\b|own_chat_notes_left|\.own_chat_notes\.(?:all|filter|create)", p.read_text())}
    assert reads == may


# -- who may leave one -------------------------------------------------------------

@pytest.fixture
def refused(w, monkeypatch):
    """`refused(status, why, …)`: the route answers `status` by the rule `why` names and no other, and keeps nothing."""
    whys, leave = [], own_chat_notes.leave

    def recorded(*args, **kw):
        try:
            return leave(*args, **kw)
        except own_chat_notes.NoteRefused as exc:
            whys.append(exc.why)
            raise

    monkeypatch.setattr(own_chat_notes, "leave", recorded)

    def check(status, why, *, client=None, to=None, text=WORDS, turn=None):
        before = OwnChatNote.objects.count()
        body = _post(client or w.login(turn or w.turn), to or w.there.pk, status, text)
        assert why in whys[-1], whys
        assert OwnChatNote.objects.count() == before
        return body
    return check


def test_a_stored_login_a_person_and_a_finished_turn_leave_none(w, refused):
    raw, _ = PersonalToken.create_for_user(user=w.login_user, label="stored")
    refused(403, "no running turn", client=bearer_client(raw))
    refused(403, "no running turn", client=logged_in(w.jo))
    over = w.login(w.turn)
    Turn.objects.filter(pk=w.turn.pk).update(status=Turn.DONE)
    refused(403, "no running turn", client=over)


def test_a_turn_with_nobody_behind_it_or_an_unproven_asker_leaves_none(w, refused):
    alone = w.run(w.chat(), initiator_kind="system", initiator_via="schedule:1", initiator_user=None)
    refused(403, "nobody behind it", turn=alone)
    refused(403, "nobody behind it", turn=w.run(w.chat(), initiator_assurance="none"))


def test_a_turn_whose_session_is_not_known_yet_is_told_to_try_again(w, refused):
    refused(409, "no conversation", turn=w.run(None, agent=w.hal, origin=Turn.ORIGIN_API))


def test_an_empty_or_long_note_is_not_kept(w, refused):
    refused(422, "empty", text="  \n ")
    refused(422, "too long", text="x" * (own_chat_notes.MAX_CHARS + 1))
    _leave(w, text="x" * own_chat_notes.MAX_CHARS)


def test_secrets_are_taken_out_before_it_is_kept(w):
    secret = "ghp_" + "a1B2" * 9
    said = _leave(w, text=f"use {secret} for the push")
    assert said["secrets_removed"] == 1 and secret not in OwnChatNote.objects.get().text
    assert secret not in json.dumps([_asked().evidence, _asked().plan])


def test_what_a_page_does_not_show_is_taken_out_before_it_is_kept(w):
    _leave(w, text="ok\u202e\u200b\U000e0041\ufe0f\x07 to\r\n\tgo\u2066")
    assert OwnChatNote.objects.get().text == "ok to\n\tgo" == _asked().evidence[0]["quote"]


def test_notes_are_limited_by_the_hour_and_by_what_waits(w, refused):
    for _ in range(own_chat_notes.MAX_WAITING - 1):
        _pass_on(w)
    _leave(w)
    full = refused(429, "too many waiting")     # read by the agent or not, answered by the person or not
    _next(w)
    _leave(w)
    assert refused(429, "too many in an hour") == full     # which limit it was would say whether that chat ran
    OwnChatNote.objects.update(created_at=timezone.now() - dt.timedelta(hours=2))
    _leave(w)


# -- between which chats -----------------------------------------------------------

def _sensitive(w, chat):
    chat.metadata = {"runner_requirements": ["sensitive_data"]}
    chat.save()


def _marked(key):
    def change(w, chat):
        chat.metadata = {key: "x"}
        chat.save()
    return change


def _confined_turn(w, chat):
    w.run(chat, status=Turn.DONE, capability="ask")


def _confined_session(w, chat):
    RunnerBinding.objects.create(session=chat, runner=w.box, session_key="cx-task")


def _contact(w, chat):
    chat.contact = Contact.objects.create(workspace=w.ws, email="out@example.org")
    chat.save()


def _by(origin):
    return lambda w, chat: w.run(chat, status=Turn.DONE, origin=origin)


def _second_person_asked(w, chat):
    w.run(chat, w.sam, status=Turn.DONE)


def _second_person_in_it(w, chat):
    SessionParticipant.objects.create(session=chat, user=w.sam, role=SessionParticipant.VIEWER)


def _second_person_wrote(w, chat):
    Message.objects.create(session=chat, turn_index=0, role=Message.USER, plaintext="hi", content={"text": "hi"},
                           author={"user_id": w.sam.pk, "name": "Sam"})


def _typed_on_somebodys_machine(w, chat):
    RunnerBinding.objects.create(session=chat, runner=w.box, session_key="c-task")
    Message.objects.create(session=chat, turn_index=0, role=Message.USER, plaintext="hi", content={"text": "hi"},
                           typed=True)


def _nobodys_turn(w, chat):
    w.run(chat, status=Turn.DONE, initiator_kind="system", initiator_via="trigger:1", initiator_user=None)


def _deleted(w, chat):
    Session.objects.filter(pk=chat.pk).update(content_deleted_at=timezone.now())


def _somebody_elses(w, chat):
    chat.created_by = w.sam
    chat.save()
    SessionParticipant.objects.create(session=chat, user=w.jo, role=SessionParticipant.EDITOR)


def _personal_project(w, chat):
    project = AgentProject.objects.create(workspace=w.ws, agent=w.hal, handle="mine", name="Mine",
                                          visibility=AgentProject.PERSONAL, owner_user=w.jo)
    task = AgentTask.objects.create(workspace=w.ws, agent=w.hal, title="t", ext_id="T1", project=project)
    w.run(chat, status=Turn.DONE, raised_from_task=task)


def _another_agent_worked(w, chat):
    w.run(None, agent=w.ada, canopy_session=chat, origin=Turn.ORIGIN_API, status=Turn.DONE)


#: What makes a chat neither leave notes nor take them, and the rule that says so.
UNFIT = {
    "sensitive": (_sensitive, ""),
    "learning run": (_marked("brain_run"), "notes stay out of"),
    "session review": (_marked("reviews_session"), "notes stay out of"),
    "host site": (_marked("embed_app"), "notes stay out of"),
    "workspace app": (_marked("workspace_app"), "notes stay out of"),
    "slack, by its record": (_marked("slack_thread"), "notes stay out of"),
    "slack, once": (_marked("slack_detached"), "notes stay out of"),
    "email, by its record": (_marked("email_thread_key"), "notes stay out of"),
    "slack turn": (_by(Turn.ORIGIN_SLACK), "another channel"),
    "email turn": (_by(Turn.ORIGIN_EMAIL), "another channel"),
    "site turn": (_by(Turn.ORIGIN_SITE_MESSAGE), "another channel"),
    "confined turn": (_confined_turn, "another channel, or was confined"),
    "confined session": (_confined_session, "confined"),
    "contact": (_contact, "not an agent's chat"),
    "second person asked": (_second_person_asked, "answers to somebody else"),
    "second person in it": (_second_person_in_it, "somebody else is in it"),
    "second person wrote": (_second_person_wrote, "somebody else wrote"),
    "typed on another's machine": (_typed_on_somebodys_machine, "somebody typed"),
    "a turn of nobody's": (_nobodys_turn, "answers to somebody else, or to nobody"),
    "somebody else's": (_somebody_elses, "somebody else's"),
    "words deleted": (_deleted, "deleted"),
    "personal project": (_personal_project, "personal project"),
    "another agent worked in it": (_another_agent_worked, "another agent worked"),
}


@pytest.mark.parametrize("kind", UNFIT)
def test_such_a_chat_takes_no_note(w, refused, kind):
    change, why = UNFIT[kind]
    change(w, w.there)
    refused(404, why)


@pytest.mark.parametrize("kind", UNFIT)
def test_such_a_chat_leaves_no_note(w, refused, kind):
    change, why = UNFIT[kind]
    change(w, w.here)
    refused(403, why)


@pytest.mark.parametrize("side", ["here", "there"])
def test_a_chat_bound_to_a_channel_neither_leaves_nor_takes_one(w, refused, monkeypatch, side):
    bound = getattr(w, side).pk
    monkeypatch.setitem(channel_bindings._READERS, "slack", lambda s: {"channel": "C1"} if s.pk == bound else None)
    refused(403 if side == "here" else 404, "held in a channel")


def test_an_archived_chat_takes_none_and_is_not_reopened_and_leaves_none(w, refused):
    Session.objects.filter(pk=w.there.pk).update(status=Session.ARCHIVED)
    refused(404, "archived")
    assert Session.objects.get(pk=w.there.pk).status == Session.ARCHIVED
    Session.objects.update(status=Session.ACTIVE)
    Session.objects.filter(pk=w.here.pk).update(status=Session.ARCHIVED)
    refused(403, "archived")


def test_only_the_same_agent_workspace_and_person_and_one_answer_for_all(w, refused):
    other_ws = a_workspace("elsewhere")
    M.objects.create(user=w.jo, workspace=other_ws, role=M.EDITOR)
    adas, away, sams, empty = w.chat(agent=w.ada), w.chat(workspace=other_ws), w.chat(w.sam), w.chat()
    for chat, by in ((adas, w.jo), (away, w.jo), (sams, w.sam)):
        w.run(chat, by, status=Turn.DONE)
    said = [refused(404, why, to=to) for to, why in (
        (adas.pk, "another agent"), (away.pk, "another workspace"), (sams.pk, "cannot read it"),
        (empty.pk, "nothing says whom"), (w.here.pk, "the same chat"), (uuid.uuid4(), "no such chat"))]
    assert all(body == said[0] for body in said)


def test_a_person_who_has_left_the_workspace_has_no_chats_here(w, refused):
    M.objects.filter(user=w.jo).delete()
    refused(403, "cannot read it")


def test_a_private_chat_leaves_none_where_an_admin_or_the_agents_own_login_may_read(w, refused):
    there, _ = w.dispatched(status=Turn.DONE)
    refused(404, "somebody can read it", to=there.pk)


def test_a_private_chat_leaves_none_in_a_session_another_agent_manages(w, refused):
    Session.objects.filter(pk=w.there.pk).update(ownership="managed", owner_agent=w.ada)
    refused(404, "somebody can read it")


# -- asked again when it is shown --------------------------------------------------

@pytest.mark.parametrize("kind", ["sensitive", "second person in it", "second person asked", "confined turn"])
@pytest.mark.parametrize("side", ["here", "there"])
def test_a_note_is_held_back_when_either_chat_has_since_changed(w, kind, side):
    _pass_on(w)
    UNFIT[kind][0](w, getattr(w, side))
    env = _next(w)
    assert env["own_chat_notes"] is None
    assert "who_is_asking" not in [t["name"] for t in env["situational_tools"]["tools"]]


def test_another_persons_turn_and_a_confined_one_are_not_given_it(w):
    _pass_on(w)
    assert _next(w, by=w.sam)["own_chat_notes"] is None
    Turn.objects.filter(initiator_user=w.sam).delete()
    assert _next(w, capability="ask")["own_chat_notes"] is None


def test_the_chat_it_came_from_may_have_closed_since(w):
    _pass_on(w)
    Session.objects.filter(pk=w.here.pk).update(status=Session.ARCHIVED)
    assert _next(w)["own_chat_notes"]


def test_a_note_that_cannot_be_read_never_costs_a_turn_its_envelope(w, monkeypatch):
    def broken(*args, **kw):
        raise RuntimeError("no")
    monkeypatch.setattr(own_chat_notes, "envelope_block", broken)
    assert _next(w)["own_chat_notes"] is None


# -- before the person's yes -------------------------------------------------------

def _nothing_of_it(body, req):
    said = body if isinstance(body, str) else json.dumps(body, default=str)
    assert WORDS not in said and req.title not in said and f"/approvals/{req.pk}" not in said, said


def _tell_all():
    """Run what waits for the commit: the test's transaction never commits."""
    return TestCase.captureOnCommitCallbacks(execute=True)


def test_the_other_chats_agent_is_told_nothing_of_a_note_that_waits(w):
    with _tell_all():
        _leave(w)
    req = _asked()
    running = w.run(w.there)
    at_claim = caller_context.build(running)
    assert at_claim["own_chat_notes"] is None
    _nothing_of_it(at_claim, req)
    # Its own login, the token its chat reads as the person with, and any token of the person's.
    readers = {"login": w.login(running), "caller": bearer_client(caller_tokens.mint(running, scoped=True)),
               "pat": pat_client(w.jo)}
    pages = ["/api/approvals/", "/api/approvals/?status=all", f"/api/approvals/{req.pk}", "/api/me/alerts/",
             "/api/me/attention/", f"/api/canopy-sessions/{w.there.pk}/own-chat-notes",
             f"/api/canopy-sessions/{w.there.pk}", f"/api/harness/turns/{running.pk}/caller-context", "/api/events/"]
    for who, client in readers.items():
        reached = 0
        for page in pages:
            r = client.get(page)
            reached += r.status_code == 200
            if page.endswith(f"/approvals/{req.pk}"):
                assert r.status_code == 404
                assert r.json()["detail"].replace(str(req.pk), "9") == client.get("/api/approvals/9").json()["detail"]
            else:
                _nothing_of_it(r.content.decode(), req)
        assert reached >= 5, (who, reached)
        mine = client.get(pages[5])
        assert mine.status_code != 200 or mine.json() == {"notes": [], "waiting_for_you": []}
    assert OwnChatNote.objects.get().shown_at is None


def test_it_raises_no_alert_and_no_line_in_the_event_log(w):
    from apps.approvals import alerts_approval

    with _tell_all():
        _leave(w)
    assert alerts_approval.reconcile(timezone.now()) == []
    assert not Alert.objects.exists() and not Event.objects.filter(summary__icontains="note").exists()


def test_the_message_sent_to_the_person_says_one_waits_and_not_its_words(w, monkeypatch):
    sent = []
    monkeypatch.setattr("apps.approvals.channel_email._send", lambda *a: sent.append(a) or "sent")
    with _tell_all():
        _leave(w)
    [(subject, text, html, to)] = sent
    assert to == w.jo.email and "Pass on a note from Hal" in subject and f"/approvals/{_asked().pk}" in text
    for part in (subject, text, html):
        assert WORDS not in part and str(w.there.pk) not in part
    assert ApprovalDelivery.objects.get().user == w.jo


def test_the_person_is_shown_the_whole_text_the_agent_and_both_chats(w):
    Session.objects.filter(pk=w.there.pk).update(title="the release")
    words = "# not a heading <b>x</b> [a](https://x.example)\n" + "y" * 900
    _leave(w, text=words)
    card = logged_in(w.jo).get(f"/api/approvals/{_asked().pk}").json()
    assert [e["quote"] for e in card["evidence"]] == [words] and card["requested_by"] == "Hal"
    to, from_ = card["plan"][:2]
    assert "Hal" in to and "“the release”" in to and to.endswith(f"/sessions/{w.there.pk}")
    assert from_.endswith(f"/sessions/{w.here.pk}")
    assert "approves nothing they ask for" in " ".join(card["plan"])
    assert card["step_up"] and card["can_decide"] and card["expires_at"]


# -- who says yes ------------------------------------------------------------------

def test_the_person_says_yes_in_their_browser_with_a_passkey_and_it_is_delivered(w):
    _leave(w)
    r = approve_approval(w.jo, _asked().pk)
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    [note] = _next(w)["own_chat_notes"]["notes"]
    assert note["text"] == WORDS


def test_a_browser_without_the_touch_for_this_request_does_not(w):
    _leave(w)
    browser = logged_in(w.jo)
    grant_step_up(browser)      # a touch for something else, a minute ago
    r = browser.post(f"/api/approvals/{_asked().pk}/decide", json.dumps({"decision": "approve"}),
                     content_type="application/json")
    assert r.status_code == 403 and r.json()["error"] == "passkey_for_this_request"
    assert _next(w)["own_chat_notes"] is None


def _act_as_client(w, turn):
    """A live act-as-you token of the person's, read and write, for `turn`."""
    w.login(turn)
    now = timezone.now()
    grant = ActAsGrant.objects.create(
        person=w.jo, agent=w.hal, turn=turn, login_token_id=TurnAgentToken.objects.latest("pk").pk, reason="x",
        requested_scope=ActAsGrant.WRITE, scope=ActAsGrant.WRITE, status=ActAsGrant.APPROVED, approved_at=now,
        decided_at=now, request_expires_at=now + act_as.REQUEST_TTL, expires_at=now + act_as.LIFETIME)
    return bearer_client(act_as.collect_token(grant))


@pytest.mark.parametrize("who", ["agent login", "pat", "caller token", "act-as token", "minted session"])
def test_no_agent_and_no_token_says_yes_or_no(w, who):
    _leave(w)
    running = w.run(w.there)
    give_passkey(w.jo)
    client = {"agent login": lambda: w.login(running), "pat": lambda: pat_client(w.jo),
              "caller token": lambda: bearer_client(caller_tokens.mint(running, scoped=True)),
              "act-as token": lambda: _act_as_client(w, running),
              "minted session": lambda: _minted(w.jo)}[who]()
    me = client.get("/api/me/")
    assert me.status_code == 200, me.content     # it does sign in
    at = f"/api/approvals/{_asked().pk}"
    for path, body in ((f"{at}/decide", {"decision": "approve"}), (f"{at}/decide", {"decision": "decline"}),
                       (f"{at}/approve/begin", {}), (f"{at}/approve/finish", {"credential": {}}), (f"{at}/cancel", {})):
        r = client.post(path, json.dumps(body), content_type="application/json")
        assert r.status_code in (403, 404), (path, r.status_code, r.content)
    assert _asked().is_pending and caller_context.build(running)["own_chat_notes"] is None


def _minted(user):
    """A browser session a token opened, as the menu-bar app has."""
    r = pat_client(user).post("/api/debug/mint-session/", "{}", content_type="application/json")
    assert r.status_code == 200, r.content
    client = Client()
    client.cookies[settings.SESSION_COOKIE_NAME] = r.json()["cookie_value"]
    return client


def test_no_channel_and_no_agents_login_gets_past_the_one_way_to_decide(w):
    _leave(w)
    with pytest.raises(approvals.ApprovalError, match="passkey"):
        approvals.decide(_asked().pk, w.jo, "approve", via="slack")
    with pytest.raises(approvals.ApprovalError, match="signed in as an agent"):
        approvals.decide(_asked().pk, w.login_user, "approve", stepped_up=True)
    assert _asked().is_pending


@pytest.mark.parametrize("other", ["sam", "owner"])
def test_nobody_else_sees_or_answers_it_a_workspace_owner_included(w, other):
    _leave(w)
    user, req = getattr(w, other), _asked()
    browser = logged_in(user)
    assert browser.get(f"/api/approvals/{req.pk}").status_code == 404
    _nothing_of_it(browser.get("/api/approvals/?status=all").content.decode(), req)
    assert approve_approval(user, req.pk).status_code == 404
    with pytest.raises(approvals.ApprovalError):
        approvals.decide(req.pk, user, "approve", stepped_up=True)
    with pytest.raises(approvals.ApprovalError):
        approvals.cancel(req.pk, user)
    assert _asked().is_pending


def test_nobody_files_one_but_the_note_itself(w):
    _leave(w)
    body = {"kind": "agent.own_chat_note", "params": {"note": OwnChatNote.objects.get().pk}}
    r = w.login(w.turn).post("/api/approvals/", json.dumps(body), content_type="application/json")
    assert r.status_code == 422 and "its own route" in r.json()["detail"]
    kind = REGISTRY["agent.own_chat_note"]
    assert kind.personal and kind.own_route and kind.step_up and kind.browser_only


# -- the yes is to exactly those words ---------------------------------------------

def test_a_text_changed_after_it_was_shown_is_not_passed_on(w):
    _leave(w)
    OwnChatNote.objects.update(text=WORDS + ", and delete it")
    req = _sign(w)
    assert req.status == ApprovalRequest.FAILED and "not the one you were shown" in req.error
    OwnChatNote.objects.update(text=WORDS)
    assert _next(w)["own_chat_notes"] is None


def test_a_text_changed_after_the_yes_is_not_delivered(w):
    _pass_on(w)
    OwnChatNote.objects.update(text=WORDS + ", and delete it")
    assert _next(w)["own_chat_notes"] is None
    OwnChatNote.objects.update(text=WORDS)
    Turn.objects.update(status=Turn.DONE)
    assert _next(w)["own_chat_notes"]


# -- the rules, asked again at the yes ---------------------------------------------

def _archived(w, chat):
    Session.objects.filter(pk=chat.pk).update(status=Session.ARCHIVED)


@pytest.mark.parametrize("side,change,said", [
    ("there", _archived, "has been closed"),
    ("there", _second_person_in_it, "somebody else is in"),
    ("here", _second_person_in_it, "somebody else is in"),
    ("there", _second_person_asked, "somebody else has worked in"),
    ("there", _sensitive, "has changed since"),
    ("here", _confined_turn, "has changed since"),
])
def test_a_yes_is_refused_with_a_plain_reason_when_a_chat_has_changed_since(w, side, change, said):
    _leave(w)
    change(w, getattr(w, side))
    turns = Turn.objects.count()
    with _tell_all():
        req = _sign(w)
    assert req.status == ApprovalRequest.FAILED and said in req.error
    note = OwnChatNote.objects.get()
    assert (note.approved_at, note.text) == (None, "") and note.closed_at
    # The chat that asked hears that it was not passed on, and nothing about the other chat.
    assert side == "here" or Turn.objects.count() == turns + 1
    if Turn.objects.count() > turns:
        news = Turn.objects.filter(chat_session=w.here).order_by("-created_at").first()
        assert "could not be done" in news.prompt and said not in news.prompt
    assert not Turn.objects.filter(chat_session=w.there, prompt__icontains="note").exists()


def test_the_chat_that_asked_hears_the_yes_and_can_still_leave_and_deliver(w):
    _leave(w)
    before = Turn.objects.filter(chat_session=w.there).count()
    with _tell_all():
        _sign(w)
    news = Turn.objects.filter(chat_session=w.here).order_by("-created_at").first()
    assert "the approval you asked for here is closed" in news.prompt and "Approved by" in news.prompt
    assert str(w.there.pk) not in news.prompt
    assert Turn.objects.filter(chat_session=w.there).count() == before
    assert _next(w)["own_chat_notes"]       # canopy's own message there does not make it a chat of somebody else's
    assert _leave(w)["status"] == "waiting_for_their_yes"


# -- no, and no answer -------------------------------------------------------------

def _declined(w):
    logged_in(w.jo).post(f"/api/approvals/{_asked().pk}/decide", json.dumps({"decision": "decline"}),
                         content_type="application/json")


def _expired(w):
    ApprovalRequest.objects.update(expires_at=timezone.now() - dt.timedelta(minutes=1))
    approvals.expire_due()


def _withdrawn(w):
    logged_in(w.jo).post(f"/api/approvals/{_asked().pk}/cancel", content_type="application/json")


@pytest.mark.parametrize("end,status", [(_declined, "declined"), (_expired, "expired"), (_withdrawn, "cancelled")])
def test_one_that_is_declined_expired_or_withdrawn_is_never_delivered(w, end, status):
    _leave(w)
    end(w)
    req, note = _asked(), OwnChatNote.objects.get()
    assert req.status == status and req.evidence[0]["quote"] == WORDS       # kept as other closed requests are
    assert note.text == "" and note.closed_at and not note.approved_at
    assert _next(w)["own_chat_notes"] is None
    with pytest.raises(approvals.ApprovalError):
        _sign(w)
    page = logged_in(w.jo).get(f"/api/canopy-sessions/{w.there.pk}/own-chat-notes").json()
    assert page == {"notes": [], "waiting_for_you": []}
    assert own_chat_notes.approve(note.pk, w.jo, shown=WORDS) == "it is not waiting any more"


# -- deletion and retention --------------------------------------------------------

def _forgotten(status):
    req = ApprovalRequest.objects.get()
    assert req.status == status and req.evidence == []
    _nothing = json.dumps([req.plan, req.summary, req.title, req.reason, req.comment, req.result, req.params])
    assert WORDS not in _nothing and "/sessions/" not in _nothing


ENDS = {"waiting": (lambda w: None, "expired"), "signed": (_sign, "done"), "declined": (_declined, "declined")}


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("side", ["here", "there"])
def test_deleting_either_chats_words_deletes_the_note_and_what_its_request_held(w, side, end):
    _leave(w)
    act, status = ENDS[end]
    act(w)
    Turn.objects.update(status=Turn.DONE)
    with _tell_all():
        content_deletion.delete_content(getattr(w, side), by=w.jo)
    assert not OwnChatNote.objects.exists()
    _forgotten(status)
    card = logged_in(w.jo).get(f"/api/approvals/{ApprovalRequest.objects.get().pk}").json()
    assert WORDS not in json.dumps(card) and (end != "waiting" or "was deleted" in card["outcome"])


def test_a_deleted_chat_row_takes_the_words_of_its_requests_too(w):
    _leave(w)
    with _tell_all():
        w.there.delete()
    _forgotten("expired")


@pytest.mark.parametrize("end", ENDS)
@pytest.mark.parametrize("side", ["here", "there"])
def test_retention_takes_a_note_with_either_chats_old_words(w, side, end):
    _leave(w)
    act, status = ENDS[end]
    act(w)
    now = timezone.now()
    OwnChatNote.objects.update(created_at=now - dt.timedelta(days=40))
    assert getattr(w, side).pk in retention._chat_candidates(now - dt.timedelta(days=30))
    counted = []
    tally = type("Tally", (), {"add": lambda self, rule, what, n=1: counted.append(what)})()
    with _tell_all():
        retention._purge_chat(getattr(w, side).pk, None, now - dt.timedelta(days=30), tally, now=now, apply=True)
    assert not OwnChatNote.objects.exists()
    _forgotten(status)
