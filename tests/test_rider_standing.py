"""Whose message may join a running dispatched turn, and act with that turn's authority (`harness.rider_standing`).

A sender who would gain by it waits, and their message then runs as a turn of its own.
"""
from __future__ import annotations

import dataclasses
import types

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents import roles
from apps.agents.models import Agent, AgentAdmin, AgentGrant
from apps.canopy_sessions.models import BRAIN_RUN_METADATA_KEY, Session, SessionParticipant
from apps.contacts.models import Contact
from apps.harness import claim, dispatch_approval, routing, sent_to_fix, turn_asker, turn_status
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.models import Runner, SentToFix, Turn
from apps.harness.turn_agent_tokens import issue
from apps.tokens.models import PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.midturn import midturn_ctx

pytestmark = pytest.mark.django_db(transaction=True)


def _user(world, name):
    user = User.objects.create_user(name, f"{name}@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=user, workspace=world.ws, role=WorkspaceMembership.EDITOR)
    return user


def _by(user):
    return who.for_user(user, via="chat", assurance=who.SESSION)


@pytest.fixture
def world():
    """An agent run by `owner` and `admin`; `editor` may use all of it and does not run it; `bot` is another
    agent's login, let in the same way."""
    owner, ws, agent, session, runner = midturn_ctx(kind=Runner.CLOUD)
    w = types.SimpleNamespace(owner=owner, ws=ws, agent=agent, session=session, runner=runner)
    agent.owner = owner
    agent.user = _user(w, "ace")
    agent.turn_mode = "auto"
    agent.save()
    w.admin, w.editor, w.other_editor, w.bot = (_user(w, n) for n in ("admin", "editor", "editor2", "bot"))
    AgentAdmin.objects.create(agent=agent, user=w.admin, granted_by=owner)
    Agent.objects.create(slug="bot", name="Bot", workspace=ws, user=w.bot, owner=owner)
    for user in (w.editor, w.other_editor, w.bot):
        AgentGrant.objects.create(agent=agent, kind=AgentGrant.PERSON, user=user, role=roles.EDITOR)
    return w


def _dispatched(w, by, **ref):
    turn, _ = harness.enqueue_turn(initiator=by, agent=w.agent, origin=Turn.ORIGIN_API,
                                   idempotency_key="a1", prompt="improve the targeting")
    if ref:
        Turn.objects.filter(pk=turn.pk).update(origin_ref={**(turn.origin_ref or {}), **ref})
    assert claim.claim_next_turn(w.runner) == turn
    Turn.objects.filter(pk=turn.pk).update(canopy_session=w.session)
    turn.refresh_from_db()
    return turn


def _message(w, by, **ref):
    turn, _ = harness.enqueue_turn(initiator=by, session=w.session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                   idempotency_key="m1", prompt="stop: the plan changed")
    if ref:
        Turn.objects.filter(pk=turn.pk).update(origin_ref={**(turn.origin_ref or {}), **ref})
        turn.refresh_from_db()
    return turn


def _joins(w, holder, message):
    """The claim and the sender's "waits behind" note give one answer; returns it."""
    said = routing.blocking_turn(message) is None
    got = claim.claim_next_turn(w.runner)
    assert (got is not None) is said
    if got is None:
        assert routing.blocking_turn(message) == holder
        message.refresh_from_db()
        assert message.status in (Turn.QUEUED, Turn.CANCELLED)
        return False
    assert got == message and got.rides_turn_id == holder.pk
    return True


def _for(user):
    return {"on_behalf_of": {"user_id": user.pk, "email": user.email, "agent": "bot"}}


# --- who joins -------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["owner", "admin", "editor"])
def test_the_person_the_turn_was_started_by_joins_it(world, name):
    by = _by(getattr(world, name))
    assert _joins(world, _dispatched(world, by), _message(world, by))


def test_the_agent_that_dispatched_the_turn_for_a_person_joins_it(world):
    first = _dispatched(world, _by(world.bot), **_for(world.owner))
    assert _joins(world, first, _message(world, _by(world.bot), **_for(world.owner)))


def test_the_person_an_agent_dispatched_it_for_joins_when_they_run_the_agent(world):
    assert _joins(world, _dispatched(world, _by(world.bot), **_for(world.owner)), _message(world, _by(world.owner)))


def test_whoever_runs_the_agent_joins_a_turn_nobody_asked_for(world):
    assert _joins(world, _dispatched(world, who.system(via="test")), _message(world, _by(world.admin)))


def test_the_person_who_set_up_a_scheduled_turn_joins_it_when_they_run_the_agent(world):
    first = _dispatched(world, who.system(via="schedule", accountable=world.owner))
    assert _joins(world, first, _message(world, _by(world.owner)))


# --- who waits -------------------------------------------------------------------------------


@pytest.mark.parametrize("holder, sender", [
    ("owner", "admin"), ("owner", "editor"), ("editor", "other_editor"), ("editor", "admin"), ("owner", "bot")])
def test_another_persons_turn_is_not_joined(world, holder, sender):
    assert not _joins(world, _dispatched(world, _by(getattr(world, holder))),
                      _message(world, _by(getattr(world, sender))))


def test_someone_who_does_not_run_the_agent_waits_for_a_turn_nobody_asked_for(world):
    assert not _joins(world, _dispatched(world, who.system(via="test")), _message(world, _by(world.editor)))


def test_someone_who_does_not_run_the_agent_waits_for_their_own_schedules_turn(world):
    """A scheduled turn holds the agent's own login, which a turn of theirs does not."""
    first = _dispatched(world, who.system(via="schedule", accountable=world.editor))
    assert not _joins(world, first, _message(world, _by(world.editor)))


@pytest.mark.parametrize("carried", ["nobody", "admin"])
def test_the_dispatching_agent_waits_when_it_now_works_for_someone_else(world, carried):
    first = _dispatched(world, _by(world.bot), **_for(world.owner))
    ref = _for(world.admin) if carried == "admin" else {}
    assert not _joins(world, first, _message(world, _by(world.bot), **ref))


def test_an_agent_that_names_the_person_does_not_join_the_turn_they_started(world):
    first = _dispatched(world, _by(world.owner))
    assert not _joins(world, first, _message(world, _by(world.bot), **_for(world.owner)))


@pytest.mark.parametrize("started_by, joins", [("admin", True), ("nobody", False)])
def test_words_someone_else_wrote_join_only_their_own_askers_turn(world, started_by, joins):
    """An agent's report runs for the person it reports to. They run the agent, but did not write it."""
    by = _by(world.admin) if started_by == "admin" else who.system(via="test")
    report = dataclasses.replace(_by(world.admin), written_by={"name": "Bot", "agent": "bot"})
    assert _joins(world, _dispatched(world, by), _message(world, report)) is joins


def test_a_message_sent_in_a_lower_role_waits(world):
    first = _dispatched(world, _by(world.owner))
    assert not _joins(world, first, _message(world, _by(world.owner), acts_as="editor"))


def _yes(user):
    return {dispatch_approval.KEY: {"user_id": user.pk, "email": user.email, "scope": "send the summary"}}


@pytest.mark.parametrize("sender, joins", [("bot", False), ("owner", True)])
def test_a_turn_carrying_a_persons_yes_takes_only_their_own_words(world, sender, joins):
    """The yes was for what they read, not for what the agent adds afterwards."""
    first = _dispatched(world, _by(world.bot), **_for(world.owner), **_yes(world.owner))
    ref = _for(world.owner) if sender == "bot" else {}
    assert _joins(world, first, _message(world, _by(getattr(world, sender)), **ref)) is joins


def test_a_message_bringing_its_own_yes_keeps_it_for_its_own_turn(world):
    first = _dispatched(world, _by(world.owner))
    assert not _joins(world, first, _message(world, _by(world.owner), **_yes(world.owner)))


@pytest.mark.parametrize("key", [turn_asker.READS_FOR, turn_asker.LIMITED_TO])
@pytest.mark.parametrize("scoped", ["turn", "message"])
def test_a_turn_scoped_to_one_persons_sessions_is_joined_only_in_that_scope(world, scoped, key):
    scope = {key: {"user_id": world.editor.pk}}
    first = _dispatched(world, who.system(via="test"), **(scope if scoped == "turn" else {}))
    message = _message(world, who.system(via="test"), **(scope if scoped == "message" else {}))
    assert not _joins(world, first, message)


def test_two_turns_held_to_one_person_join_only_when_they_answer_to_the_same_one(world):
    held = {turn_asker.LIMITED_TO: {"user_id": world.editor.pk}}
    assert not _joins(world, _dispatched(world, _by(world.owner), **held), _message(world, _by(world.admin), **held))


def test_a_contact_never_joins(world):
    contact = Contact.objects.create(workspace=world.ws, email="visitor@example.org")
    first = _dispatched(world, who.system(via="test"))
    message = _message(world, _by(world.owner))
    Turn.objects.filter(pk=message.pk).update(initiator_kind=who.CONTACT, initiator_user=None,
                                              initiator_contact=contact, initiator_assurance="dmarc")
    message.refresh_from_db()
    assert not routing.may_ride(message, first)


def test_a_sender_canopy_cannot_vouch_for_waits(world):
    first = _dispatched(world, _by(world.owner))
    message = _message(world, _by(world.owner))
    Turn.objects.filter(pk=message.pk).update(initiator_assurance=who.HOST_SIGNED)
    message.refresh_from_db()
    assert not routing.may_ride(message, first)


def test_a_conversation_filed_in_another_workspace_is_not_joined(world):
    first = _dispatched(world, _by(world.owner))
    elsewhere = Workspace.objects.create(slug="w2", display_name="W2", created_by=world.owner)
    message = _message(world, _by(world.owner))
    assert routing.may_ride(message, first)
    Session.objects.filter(pk=world.session.pk).update(workspace=elsewhere)
    assert not routing.may_ride(Turn.objects.get(pk=message.pk), first)


def _sensitive(w, first):
    Session.objects.filter(pk=w.session.pk).update(metadata={"runner_requirements": ["sensitive_data"]})


def _learning(w, first):
    Session.objects.filter(pk=w.session.pk).update(metadata={BRAIN_RUN_METADATA_KEY: 1})


def _learning_dispatch(w, first):
    Turn.objects.filter(pk=first.pk).update(initiator_via="brain-run")


def _a_job(w, first):
    Turn.objects.filter(pk=first.pk).update(job="refresh", job_repo="canopy-web")


@pytest.mark.parametrize("make", [_sensitive, _learning, _learning_dispatch, _a_job])
def test_a_private_run_or_a_job_is_never_joined(world, make):
    first = _dispatched(world, _by(world.owner))
    message = _message(world, _by(world.owner))
    assert routing.may_ride(message, first)
    make(world, first)
    assert not routing.may_ride(Turn.objects.get(pk=message.pk), Turn.objects.get(pk=first.pk))


def test_a_repos_turn_is_joined_only_by_the_one_who_dispatched_it(world):
    """It acts as its asker and holds its project's secrets, and has no agent anyone runs."""
    session = Session.objects.create(workspace=world.ws, created_by=world.owner, project="repo")
    holder = Turn.objects.create(project="repo", workspace=world.ws, origin=Turn.ORIGIN_API, idempotency_key="p1",
                                 status=Turn.RUNNING, claimed_by=world.runner, canopy_session=session,
                                 **_by(world.owner).fields())
    for user, joins in ((world.owner, True), (world.admin, False)):
        message = Turn(chat_session=session, status=Turn.QUEUED, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                       **_by(user).fields())
        assert routing.may_ride(message, holder) is joins


# --- the turn stays what it was ---------------------------------------------------------------


def test_a_message_changes_nothing_about_the_turn_it_joins(world):
    """Who it answers to, its mode, its login and the record it was sent to fix; and the message's own turn
    holds none of them."""
    first = _dispatched(world, _by(world.bot), **_for(world.owner))
    SentToFix.objects.create(turn=first, kind=SentToFix.INVESTIGATION, record_id=7, sent_by=world.owner,
                             answers_for=world.owner)
    raw = issue(first, world.runner)["token"]
    token = PersonalToken.objects.get(turn_grant__turn=first)
    cred = {"type": "pat", "id": token.pk}

    def facts():
        user = User.objects.get(pk=world.agent.user_id)
        turn_asker.remember(user, cred)
        serving = sent_to_fix.own_turn(user)
        row = Turn.objects.get(pk=first.pk)
        return (serving, turn_asker.standing(user), row.turn_mode, row.turn_mode_basis, row.initiator_user_id,
                row.capability, row.origin_ref, list(SentToFix.objects.values_list("turn_id", flat=True)))

    before = facts()
    assert raw and before[0] == first and before[1].person_id == world.owner.pk
    message = _message(world, _by(world.owner))
    assert _joins(world, first, message)
    harness.mark_running(message)
    assert facts() == before
    assert not SentToFix.objects.filter(turn=message).exists()


def test_the_sender_is_told_their_message_waits(world, settings):
    """The send's answer follows the same rule: one that will not join says it is not delivered yet."""
    settings.CHAT_STUB_EXECUTOR = False
    first = _dispatched(world, _by(world.owner))
    SessionParticipant.objects.create(session=world.session, user=world.admin, role=SessionParticipant.EDITOR)

    def send(user):
        client = Client()
        client.force_login(user)
        r = client.post(f"/api/canopy-sessions/{world.session.pk}/send", {"text": "stop"},
                        content_type="application/json")
        assert r.status_code == 200, r.content
        return r.json()

    other = send(world.admin)
    assert other["queued_behind"]["turn_id"] == str(first.pk) and "Not delivered yet" in other["note"]
    assert send(world.owner)["queued_behind"] is None


def test_the_composer_never_promises_delivery_into_a_dispatched_turn(world):
    """Its line is one for everyone looking, and only some of them would join."""
    first = _dispatched(world, _by(world.owner))
    message = _message(world, _by(world.owner))
    assert _joins(world, first, message)
    harness.mark_running(message)
    assert turn_status.midturn_of(Turn.objects.get(pk=message.pk), menu_pending=False) == (False, None)
