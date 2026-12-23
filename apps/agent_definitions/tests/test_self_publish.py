"""A stored agent publishes itself on the turns a repo agent may merge its own pull request on
(its asker may change it: `agent_edit`), and on no others."""
from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from apps.agents import roles
from apps.agents.models import Agent, AgentAdmin, AgentDefinitionRevision, AgentGrant
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions.models import Session
from apps.contacts.models import Contact
from apps.harness import caller_context, turn_agent_tokens, turn_close
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_member
from tests.fixtures.stored_agents import SLUG, _draft, _post
from tests.token_helpers import bearer_client, pat_client

pytestmark = pytest.mark.django_db


@pytest.fixture
def ace(w, agent):
    """Another agent, whose login administers `scout`."""
    login = a_member(w["ws"], email="ace@agents.test", role=WorkspaceMembership.EDITOR)
    ace = Agent.objects.create(slug="ace", name="ACE", workspace=w["ws"], owner=w["owner"], user=login)
    AgentAdmin.objects.create(agent=agent, user=login, granted_by=w["owner"])
    return ace


def _line(agent, user):
    """The whole agent, without changing it."""
    AgentGrant.objects.create(agent=agent, kind=AgentGrant.PERSON, user=user, role=roles.READ_WRITE,
                              subject_key=AgentGrant.key_of(AgentGrant.PERSON, user_id=user.pk))


def _turn(w, agent, asker, **kw):
    box = Runner.objects.create(name=uuid.uuid4().hex, kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"],
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now())
    RunnerAssignment.objects.create(agent=agent, runner=box,
                                    rank=RunnerAssignment.objects.filter(agent=agent).count())
    fields = dict(agent=agent, origin="api", prompt="fix yourself", idempotency_key=uuid.uuid4().hex,
                  status=Turn.RUNNING, claimed_by=box, initiator_kind="user", initiator_user=asker,
                  initiator_assurance="pat", initiator_via="api")
    return Turn.objects.create(**{**fields, **kw})


def _login(turn):
    return bearer_client(turn_agent_tokens.issue(turn, turn.claimed_by)["token"])


def _publish(client, number=2, **body):
    return _post(client, f"/api/agents/{SLUG}/definition/revisions/{number}/publish", body)


def _live(agent):
    agent.refresh_from_db()
    return agent.live_revision.number


def test_dispatched_by_an_admin_agent_it_publishes_and_rolls_back_itself(w, agent, ace):
    turn = _turn(w, agent, ace.user)
    grant = caller_context.build(turn)["ship_grant"]
    assert grant["repo"] == "canopy:scouts/scout" and "publish" in grant["actions"]
    me = _login(turn)
    draft = _draft(me).json()
    assert draft["author"]["by_agent"] and draft["approval_id"] is None
    assert not ApprovalRequest.objects.exists()
    assert me.get(f"/api/agents/{SLUG}/definition").json()["can_publish"] is True
    r = _publish(me)
    assert r.status_code == 200, r.content
    assert (r.json()["published_by"], r.json()["published_by_agent"], _live(agent)) == ("scout (agent)", "scout", 2)
    assert _post(me, f"/api/agents/{SLUG}/definition/rollback", {"revision": 1}).status_code == 201
    assert _live(agent) == 3


def _refused(client, agent):
    assert client.get(f"/api/agents/{SLUG}/definition").json()["can_publish"] is False
    assert _publish(client).status_code == 403
    assert _post(client, f"/api/agents/{SLUG}/definition/rollback", {"revision": 1}).status_code == 403
    assert _live(agent) == 1


def _publishes(client, agent):
    draft = _draft(client).json()
    assert draft["approval_id"] is None and not ApprovalRequest.objects.exists()
    assert client.get(f"/api/agents/{SLUG}/definition").json()["can_publish"] is True
    r = _publish(client)
    assert r.status_code == 200, r.content
    assert (r.json()["published_by"], r.json()["published_by_agent"], _live(agent)) == ("scout (agent)", "scout", 2)


def _chat(w, agent, asker, **kw):
    """The asker's message in a chat with the agent: the turn names the chat, not the agent."""
    chat = Session.objects.create(workspace=w["ws"], agent=agent, title="fix", created_by=asker)
    turn = _turn(w, agent, asker, origin="canopy_web_chat", **kw)
    turn.agent, turn.chat_session = None, chat
    turn.save()
    return turn


@pytest.mark.parametrize("make", [_turn, _chat])
@pytest.mark.parametrize("who", ["owner", "admin", "editor"])
def test_on_the_turn_of_anyone_who_may_change_it_it_publishes_itself(w, agent, who, make):
    turn = make(w, agent, w[who])
    assert "agent_edit" in caller_context.build(turn)["permissions"]     # what a repo agent's own-repo rail reads
    _publishes(_login(turn), agent)


@pytest.mark.parametrize("set_up_by", [None, "owner", "editor", "bot"])
def test_on_its_own_schedule_it_publishes_itself(w, agent, set_up_by):
    _publishes(_login(_turn(w, agent, w[set_up_by] if set_up_by else None, initiator_kind="system",
                            initiator_assurance="internal", initiator_via="schedule")), agent)


def test_on_a_turn_it_sent_itself_it_publishes_itself(w, agent):
    _publishes(_login(_turn(w, agent, w["bot"])), agent)


@pytest.fixture
def worker(w, agent):
    """A member whose line gives them the whole agent (`write`) but not changing it."""
    user = a_member(w["ws"], email="wren@dimagi.com", role=WorkspaceMembership.VIEWER)
    _line(agent, user)
    return user


@pytest.mark.parametrize("make", [_turn, _chat])
def test_a_member_who_may_not_change_it_does_not_get_it_published(w, agent, worker, make):
    turn = make(w, agent, worker)
    held = caller_context.build(turn)["permissions"]
    assert "write" in held and "agent_edit" not in held
    me = _login(turn)
    assert _draft(me).status_code == 403
    assert _draft(pat_client(w["editor"])).status_code == 201
    _refused(me, agent)


def test_nor_through_a_schedule_or_a_dispatch_of_theirs(w, agent, worker):
    """canopy or the agent itself started the turn, but that member is behind it."""
    assert _draft(pat_client(w["editor"])).status_code == 201
    carried = {"on_behalf_of": {"user_id": worker.pk, "email": worker.email}}
    for turn in (_turn(w, agent, worker, initiator_kind="system", initiator_via="schedule"),
                 _turn(w, agent, w["bot"], origin_ref=carried)):
        assert "agent_edit" in caller_context.build(turn)["permissions"]
        _refused(_login(turn), agent)


def test_a_viewers_turn_cannot_even_draft(w, agent):
    me = _login(_turn(w, agent, w["viewer"]))
    assert _draft(me).status_code == 403
    assert _draft(pat_client(w["editor"])).status_code == 201
    _refused(me, agent)


def test_a_contacts_turn_is_refused(w, agent):
    contact = Contact.objects.create(workspace=w["ws"], email="cara@elsewhere.test")
    assert _draft(pat_client(w["editor"])).status_code == 201
    for turn in (_turn(w, agent, None, initiator_kind="contact", initiator_contact=contact,
                       initiator_assurance=Contact.AUTH_DMARC, initiator_via="email"),
                 _turn(w, agent, w["owner"], initiator_kind="system", initiator_contact=contact,
                       initiator_via="trigger")):                       # a mail trigger they set off
        _refused(_login(turn), agent)


def test_an_unverified_asker_is_refused(w, agent, ace):
    assert _draft(pat_client(w["editor"])).status_code == 201
    for asker in (w["owner"], w["admin"], w["editor"], ace.user):
        _refused(_login(_turn(w, agent, asker, initiator_assurance="")), agent)


def test_a_confined_turn_is_refused_whoever_asked(w, agent):
    """It is never given the agent's login; one that became confined after is refused with it."""
    for asker in (w["owner"], w["editor"]):
        with pytest.raises(turn_agent_tokens.Refused):
            _login(_turn(w, agent, asker, capability="read"))
    turn = _turn(w, agent, w["owner"])
    me = _login(turn)
    assert _draft(me).status_code == 201
    Turn.objects.filter(pk=turn.pk).update(capability="read")
    assert _publish(me).status_code == 403 and _live(agent) == 1


def test_an_agent_that_may_not_change_it_is_refused(w, agent):
    nova = Agent.objects.create(slug="nova", name="Nova", workspace=w["ws"], owner=w["owner"],
                                user=a_member(w["ws"], email="nova@agents.test", role=WorkspaceMembership.VIEWER))
    _line(agent, nova.user)
    assert _draft(pat_client(w["editor"])).status_code == 201
    _refused(_login(_turn(w, agent, nova.user)), agent)


@pytest.mark.parametrize("asker", ["admin", "ace"])
def test_a_role_taken_away_takes_publishing_with_it(w, agent, ace, asker):
    user = {**w, "ace": ace.user}[asker]
    me = _login(_turn(w, agent, user))
    assert _draft(me).status_code == 201
    AgentAdmin.objects.filter(agent=agent, user=user).delete()
    WorkspaceMembership.objects.filter(user=user).update(role=WorkspaceMembership.VIEWER)
    assert _publish(me).status_code == 403 and _live(agent) == 1


def test_only_the_turns_own_login_proves_the_turn(w, agent, ace):
    """A stored PAT naming a granted turn, or the login of a turn that ended, is not on it."""
    turn = _turn(w, agent, ace.user)
    assert _draft(pat_client(w["editor"])).status_code == 201
    r = _post(pat_client(w["bot"]), f"/api/agents/{SLUG}/definition/revisions/2/publish",
              HTTP_X_CANOPY_TURN_ID=str(turn.pk))
    assert r.status_code == 403
    me = _login(turn)
    turn_close.close_turn(turn, Turn.DONE, from_states=[Turn.RUNNING])
    assert _publish(me).status_code in (401, 403) and _live(agent) == 1


def test_it_never_publishes_itself_without_its_tests(w, agent, ace):
    me = _login(_turn(w, agent, ace.user))
    assert _draft(me).status_code == 201
    r = _publish(me, skip_checks=True)
    assert r.status_code == 403 and r.json()["reason"] == "skip_checks" and _live(agent) == 1


def test_a_passing_check_publishes_only_while_the_asker_may_change_it(w, agent):
    from apps.agent_definitions import checks

    turn = _turn(w, agent, w["editor"])
    record = {"by": w["bot"].pk, "admin_agent": agent.pk, "own_turn": str(turn.pk), "status": "passed"}
    assert _draft(_login(turn)).status_code == 201
    rev = AgentDefinitionRevision.objects.get(agent=agent, number=2)
    checks._publish(rev, {**record, "own_turn": None})
    assert _live(agent) == 1
    members = WorkspaceMembership.objects.filter(user=w["editor"])
    members.update(role=WorkspaceMembership.VIEWER)
    checks._publish(rev, record)
    assert _live(agent) == 1
    members.update(role=WorkspaceMembership.EDITOR)
    checks._publish(rev, record)
    assert _live(agent) == 2
