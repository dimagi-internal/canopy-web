"""A stored agent publishes itself on the turns a repo agent may merge its own pull request on
(its envelope's `ship_grant`), and on no others."""
from __future__ import annotations

import uuid

import pytest
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin, AgentDefinitionRevision
from apps.approvals.models import ApprovalRequest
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


@pytest.mark.parametrize("who", ["owner", "admin", "editor"])
def test_a_persons_turn_has_no_ship_grant_so_its_draft_asks(w, agent, who):
    turn = _turn(w, agent, w[who])
    assert caller_context.build(turn)["ship_grant"] is None
    me = _login(turn)
    assert _draft(me).json()["approval_id"]
    _refused(me, agent)


def test_a_viewers_turn_cannot_even_draft(w, agent):
    me = _login(_turn(w, agent, w["viewer"]))
    assert _draft(me).status_code == 403
    assert _draft(pat_client(w["editor"])).status_code == 201
    _refused(me, agent)


def test_every_other_turn_is_refused(w, agent, ace):
    nova = Agent.objects.create(slug="nova", name="Nova", workspace=w["ws"], owner=w["owner"],
                                user=a_member(w["ws"], email="nova@agents.test", role=WorkspaceMembership.EDITOR))
    assert _draft(pat_client(w["editor"])).status_code == 201
    AgentAdmin.objects.create(agent=agent, user=w["bot"], granted_by=w["owner"])   # no way round it
    for turn in (_turn(w, agent, nova.user),                            # an agent that does not administer it
                 _turn(w, agent, w["bot"]),                             # itself
                 _turn(w, agent, None, initiator_kind="system"),        # a schedule
                 _turn(w, agent, ace.user, initiator_assurance="")):    # nothing proved who asked
        _refused(_login(turn), agent)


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


def test_a_dispatcher_that_lost_its_admin_takes_the_grant_with_it(w, agent, ace):
    me = _login(_turn(w, agent, ace.user))
    assert _draft(me).status_code == 201
    AgentAdmin.objects.filter(agent=agent, user=ace.user).delete()
    assert _publish(me).status_code == 403 and _live(agent) == 1


def test_it_never_publishes_itself_without_its_tests(w, agent, ace):
    me = _login(_turn(w, agent, ace.user))
    assert _draft(me).status_code == 201
    r = _publish(me, skip_checks=True)
    assert r.status_code == 403 and r.json()["reason"] == "skip_checks" and _live(agent) == 1


def test_a_passing_check_publishes_only_while_the_grant_stands(w, agent, ace):
    from apps.agent_definitions import checks

    turn = _turn(w, agent, ace.user)
    record = {"by": w["bot"].pk, "admin_agent": agent.pk, "own_turn": str(turn.pk), "status": "passed"}
    assert _draft(_login(turn)).status_code == 201
    rev = AgentDefinitionRevision.objects.get(agent=agent, number=2)
    checks._publish(rev, {**record, "own_turn": None})
    assert _live(agent) == 1
    checks._publish(rev, record)
    assert _live(agent) == 2
