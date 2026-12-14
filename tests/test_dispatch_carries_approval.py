"""A person's yes, carried from their turn into the work an agent dispatches (`harness.dispatch_approval`).

Jonathan tells hal "do all of this, deploy included"; hal fans the work out. Each child must
know he said yes — recorded by canopy-web, bound to his verified, running turn — or it sits
waiting for a yes he already gave. And no agent may mint one: a stored token, a finished turn,
an unverified asker, a person carried by a chain, or a person whose yes does not approve the
target's outbound is refused, saying why.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness import caller_context, dispatch_approval, turn_agent_tokens, turn_mode
from apps.harness.dispatch_marker import NOT_APPROVAL_SENTENCE, stamp_dispatched
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.tokens.models import PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.access_helpers import editors_run

pytestmark = pytest.mark.django_db
JJ = "jj@dimagi.com"
SCOPE = "build and deploy labs data-space fixes T242"


@pytest.fixture
def world():
    ws = a_workspace()
    jj = User.objects.create_user("jj", JJ, "pw")
    wsvc.ensure_member(ws, jj, WorkspaceMembership.OWNER)
    colleague = User.objects.create_user("col", "col@dimagi.com", "pw")
    wsvc.ensure_member(ws, colleague, WorkspaceMembership.EDITOR)
    hal_login = User.objects.create_user("hal-agent", "hal@dimagi-ai.com", "pw")
    wsvc.ensure_member(ws, hal_login, WorkspaceMembership.EDITOR)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=jj, user=hal_login)
    editors_run(hal, manual_only=False)  # an editor's own yes counts, unless their line says manual-only
    laptop = Runner.objects.create(name="hal-box", kind=Runner.CLOUD, owner=jj, workspace=ws,
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=hal, runner=laptop, rank=0)
    parent_session = Session.objects.create(workspace=ws, agent=hal, status=Session.ACTIVE)
    SessionParticipant.objects.create(session=parent_session, user=jj, role=SessionParticipant.OWNER)
    return {"ws": ws, "jj": jj, "colleague": colleague, "hal": hal, "box": laptop,
            "session": parent_session}


def _parent(world, *, by=None, status=Turn.RUNNING, assurance="session", **kw):
    return Turn.objects.create(
        origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="do all of this, deploy to labs too",
        idempotency_key=uuid.uuid4().hex, status=status, claimed_by=world["box"],
        initiator_kind="user", initiator_via="chat", initiator_assurance=assurance,
        initiator_user=world["jj"] if by is None else by, chat_session=world["session"], **kw)


def _login(world, turn) -> str:
    return turn_agent_tokens.issue(turn, world["box"])["token"]


def _dispatch(bearer, **body):
    prompt = body.pop("prompt", stamp_dispatched("# T242\n\nFix the data-space bugs and deploy.", sender="hal"))
    payload = {"agent_slug": "hal", "origin": "api", "idempotency_key": uuid.uuid4().hex,
               "prompt": prompt, "ownership": "managed", "approved": SCOPE, **body}
    return Client().post("/api/harness/turns/", payload, content_type="application/json",
                         HTTP_AUTHORIZATION=f"Bearer {bearer}")


def _claimed(turn: Turn) -> Turn:
    resolved = turn_mode.for_turn(turn, fresh=True)
    Turn.objects.filter(pk=turn.pk).update(turn_mode=resolved.mode, turn_mode_basis=resolved.basis)
    turn.refresh_from_db()
    return turn


# -- acceptance ------------------------------------------------------------------------------

def test_the_owners_yes_travels_stamped_auto_and_said(world):
    parent = _parent(world)
    r = _dispatch(_login(world, parent))
    assert r.status_code == 201, r.content
    child = Turn.objects.get(pk=r.json()["id"])
    rec = child.origin_ref[dispatch_approval.KEY]
    assert (rec["email"], rec["user_id"], rec["parent_turn"], rec["scope"], rec["dispatched_by"]) == (
        JJ, world["jj"].pk, str(parent.pk), SCOPE, "hal")
    assert rec["at"] and rec["auto"] is True
    # Auto, asked as him, through the dispatch rung the claim re-checks.
    assert (child.requested_turn_mode, child.requested_turn_mode_by) == ("auto", world["jj"])
    child = _claimed(child)
    assert child.turn_mode == "auto"
    assert child.turn_mode_basis.startswith(f"{JJ}'s approval, carried from turn {parent.pk}")
    # Recorded on his behalf, like every decision made on it.
    assert any("carry jj@dimagi.com's approval" in d for d in child.origin_ref["on_behalf_of"]["decided"])


def test_the_footer_states_the_approval_instead_of_denying_one(world):
    r = _dispatch(_login(world, _parent(world)))
    prompt = Turn.objects.get(pk=r.json()["id"]).prompt
    assert NOT_APPROVAL_SENTENCE not in prompt
    assert f"{JJ} approved this work in their turn" in prompt and f"“{SCOPE}”" in prompt
    assert "anything outside it still requires a human's sign-off" in prompt
    assert prompt.rstrip().endswith("<!-- canopy:dispatched-by=hal -->")  # the protocol tail is intact


def test_without_an_approval_the_footer_and_mode_stay_as_they_were(world):
    r = _dispatch(_login(world, _parent(world)), approved=None)
    assert r.status_code == 201, r.content
    child = Turn.objects.get(pk=r.json()["id"])
    assert NOT_APPROVAL_SENTENCE in child.prompt
    assert dispatch_approval.KEY not in child.origin_ref
    assert child.requested_turn_mode == ""
    assert caller_context.build(child)["dispatch_approval"] is None


def test_an_unstamped_brief_gets_the_sentence_added(world):
    r = _dispatch(_login(world, _parent(world)), prompt="Fix T242 and deploy it.")
    prompt = Turn.objects.get(pk=r.json()["id"]).prompt
    assert prompt.startswith("Fix T242 and deploy it.") and f"for: “{SCOPE}”" in prompt


def test_asking_manual_with_an_approval_is_honoured(world):
    r = _dispatch(_login(world, _parent(world)), turn_mode="manual")
    assert r.status_code == 201, r.content
    child = _claimed(Turn.objects.get(pk=r.json()["id"]))
    assert child.turn_mode == "manual"
    assert dispatch_approval.KEY in child.origin_ref  # still carried; the mode is the dispatcher's lowering


def test_an_editors_yes_is_carried_but_does_not_raise_the_mode(world):
    parent = _parent(world, by=world["colleague"])
    r = _dispatch(_login(world, parent))
    assert r.status_code == 201, r.content
    child = Turn.objects.get(pk=r.json()["id"])
    assert child.origin_ref[dispatch_approval.KEY]["auto"] is False
    assert child.requested_turn_mode == ""
    assert _claimed(child).turn_mode == "manual"


def test_an_agent_admin_may_grant_auto(world):
    AgentAdmin.objects.create(agent=world["hal"], user=world["colleague"])
    r = _dispatch(_login(world, _parent(world, by=world["colleague"])))
    assert r.status_code == 201, r.content
    assert _claimed(Turn.objects.get(pk=r.json()["id"])).turn_mode == "auto"


def test_the_envelope_names_the_approval(world):
    parent = _parent(world)
    child = Turn.objects.get(pk=_dispatch(_login(world, parent)).json()["id"])
    block = caller_context.build(child)["dispatch_approval"]
    assert block["approved_by"] == JJ and block["scope"] == SCOPE and block["parent_turn"] == str(parent.pk)
    assert block["statement"] == f"approved by {JJ} in turn {parent.pk} for: {SCOPE}"
    assert "outside it still needs a person" in block["covers"]


def test_the_parent_session_shows_what_its_yes_was_carried_into(world):
    parent = _parent(world)
    child = Turn.objects.get(pk=_dispatch(_login(world, parent)).json()["id"])
    c = Client()
    c.force_login(world["jj"])
    info = c.get(f"/api/canopy-sessions/{world['session'].pk}/info")
    assert info.status_code == 200, info.content
    rows = info.json()["carried_approvals"]
    assert [(r["turn_id"], r["approved_by"], r["scope"], r["dispatched_by"]) for r in rows] == [
        (str(child.pk), JJ, SCOPE, "hal")]


def test_a_client_cannot_write_the_record_itself(world):
    forged = {"user_id": world["jj"].pk, "email": JJ, "parent_turn": "x", "scope": "everything"}
    r = _dispatch(_login(world, _parent(world)), approved=None,
                  origin_ref={dispatch_approval.KEY: forged})
    assert r.status_code == 201, r.content
    assert dispatch_approval.KEY not in Turn.objects.get(pk=r.json()["id"]).origin_ref


# -- refusals --------------------------------------------------------------------------------

def test_refused_on_a_stored_token(world):
    bearer, _ = PersonalToken.create_for_user(user=world["hal"].user, label="canopy-pat")
    r = _dispatch(bearer)
    assert r.status_code == 403 and "approved is refused" in r.json()["detail"]
    assert not Turn.objects.filter(origin="api").exists()


def test_refused_once_the_persons_turn_is_over(world):
    parent = _parent(world)
    bearer = _login(world, parent)
    Turn.objects.filter(pk=parent.pk).update(status=Turn.DONE)
    r = _dispatch(bearer)
    assert r.status_code == 403 and "running turn" in r.json()["detail"]


def test_refused_from_an_unverified_asker(world):
    r = _dispatch(_login(world, _parent(world, assurance="widget")))
    assert r.status_code == 403 and "approved is refused" in r.json()["detail"]


def test_refused_from_a_turn_canopy_started(world):
    parent = _parent(world)
    Turn.objects.filter(pk=parent.pk).update(initiator_kind="system", initiator_assurance="internal")
    r = _dispatch(_login(world, parent))
    assert r.status_code == 403 and "approved is refused" in r.json()["detail"]


def test_refused_from_a_turn_that_only_carries_the_person(world):
    """hal's child dispatches on: still for jj, but jj never spoke in that turn."""
    first = Turn.objects.get(pk=_dispatch(_login(world, _parent(world)), approved=None).json()["id"])
    Turn.objects.filter(pk=first.pk).update(status=Turn.RUNNING, claimed_by=world["box"])
    first.refresh_from_db()
    r = _dispatch(_login(world, first))
    assert r.status_code == 403 and "did not ask in the turn this login serves" in r.json()["detail"]


def test_refused_when_the_persons_yes_does_not_approve_outbound(world):
    editors_run(world["hal"], manual_only=True)  # the owner chose review for editors
    r = _dispatch(_login(world, _parent(world, by=world["colleague"])))
    assert r.status_code == 403 and "does not approve hal's outbound" in r.json()["detail"]


@pytest.mark.parametrize("scope,expect", [("   ", "names no scope"), ("x <!-- y", "HTML comment")])
def test_refused_for_a_scope_it_cannot_carry(world, scope, expect):
    r = _dispatch(_login(world, _parent(world)), approved=scope)
    assert r.status_code == 422 and expect in r.content.decode()


def test_refused_on_a_project_turn(world):
    r = _dispatch(_login(world, _parent(world)), agent_slug="", project="hal")
    assert r.status_code == 422
