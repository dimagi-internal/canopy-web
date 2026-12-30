"""An agent acting ON BEHALF OF the person in its turn (apps/harness/turn_asker.py).

hal, in Jonathan's session, dispatches eva's turn pinned to Jonathan's cloud box. hal
administers neither; on the login canopy-web issued for Jonathan's turn it is working for
him, so canopy-web judges the pin as Jonathan, and the pin goes through, recorded. Nobody
declares it: canopy-web works the person out from the login. A stored token, a finished
turn, an unverified asker or a turn canopy itself started work for no one — the agent acts
as itself. `X-Canopy-On-Behalf-Of` still asserts it, and naming anyone else refuses.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.agents.models import Agent, AgentAdmin
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness import initiator as who
from apps.harness import turn_agent_tokens
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.tokens.models import PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.access_helpers import editors_run
from tests.fixtures.built_once import built_once
from tests.fixtures.runners import online_runner
from tests.fixtures.turns import asked_turn

pytestmark = pytest.mark.django_db
JJ = "jj@dimagi.com"


@built_once
def world():
    ws = a_workspace()
    jj = User.objects.create_user("jj", JJ, "pw")
    wsvc.ensure_member(ws, jj, WorkspaceMembership.OWNER)
    colleague = User.objects.create_user("col", "col@dimagi.com", "pw")
    wsvc.ensure_member(ws, colleague, WorkspaceMembership.EDITOR)
    hal_login = User.objects.create_user("hal-agent", "hal@dimagi-ai.com", "pw")
    wsvc.ensure_member(ws, hal_login, WorkspaceMembership.EDITOR)
    eva_login = User.objects.create_user("eva-agent", "eva@dimagi-ai.com", "pw")
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=jj, user=hal_login)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=jj, user=eva_login)
    editors_run(hal)
    editors_run(eva)
    laptop = _runner("haldimagi-mbp-cdp", jj, ws, Runner.EMDASH)
    RunnerAssignment.objects.create(agent=hal, runner=laptop, rank=0)
    cloud = _runner("cloud-ec2-2", jj, ws, Runner.CLOUD)
    RunnerAssignment.objects.create(agent=eva, runner=cloud, rank=0)
    return {"ws": ws, "jj": jj, "colleague": colleague, "hal": hal, "eva": eva,
            "laptop": laptop, "cloud": cloud}


def _runner(name, owner, ws, kind):
    return online_runner(name, owner, kind=kind, workspace=ws)


def _turn(world, *, by=None, status=Turn.RUNNING, assurance="session", **kw):
    by = world["jj"] if by is None else by
    kw.setdefault("agent", world["hal"])
    return asked_turn(by, prompt="republish it on cloud-ec2-2", status=status, claimed_by=world["laptop"],
                      initiator_assurance=assurance, **kw)


def _login(world, turn, session=None) -> str:
    if session is not None:
        return turn_agent_tokens.issue_for_session(turn, world["laptop"], session)["token"]
    return turn_agent_tokens.issue(turn, world["laptop"])["token"]


def _dispatch(world, bearer, *, on_behalf_of=None, **body):
    headers = {"HTTP_AUTHORIZATION": f"Bearer {bearer}"}
    if on_behalf_of:
        headers["HTTP_X_CANOPY_ON_BEHALF_OF"] = on_behalf_of
    payload = {"agent_slug": "eva", "origin": "api", "idempotency_key": uuid.uuid4().hex,
               "prompt": "republish the KB", "runner_id": str(world["cloud"].pk),
               "ownership": "managed", **body}
    return Client().post("/api/harness/turns/", payload, content_type="application/json", **headers)


def test_in_jonathans_turn_hal_works_for_him_without_saying_so(world):
    turn = _turn(world)
    r = _dispatch(world, _login(world, turn))
    assert r.status_code == 201, r.content
    made = Turn.objects.get(pk=r.json()["id"])
    assert made.pinned_runner == world["cloud"]
    ob = made.origin_ref["on_behalf_of"]
    assert (ob["email"], ob["user_id"], ob["turn"]) == (JJ, world["jj"].pk, str(turn.pk))


def test_on_a_stored_token_hal_acts_for_itself_and_may_not_pin(world):
    bearer, _ = PersonalToken.create_for_user(user=world["hal"].user, label="canopy-pat")
    r = _dispatch(world, bearer)
    assert r.status_code == 403 and "pinning eva's turn" in r.json()["detail"]


def test_a_turn_canopy_started_works_for_no_one(world):
    """A schedule's turn: hal acts as itself, and the next agent is told so."""
    turn = _turn(world)
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="system", initiator_assurance="internal")
    r = _dispatch(world, _login(world, turn), runner_id=None)
    assert r.status_code == 201, r.content
    made = Turn.objects.get(pk=r.json()["id"])
    assert "on_behalf_of" not in made.origin_ref
    assert who.describe(made)["on_behalf_of"] is None  # said outright, never left out


def test_a_chain_of_agents_keeps_the_person(world):
    """Jonathan asks hal; hal dispatches eva; eva's login dispatches on — still for him."""
    first = _dispatch(world, _login(world, _turn(world)), runner_id=None)
    eva_turn = Turn.objects.get(pk=first.json()["id"])
    Turn.objects.filter(pk=eva_turn.pk).update(status=Turn.RUNNING, claimed_by=world["laptop"])
    eva_turn.refresh_from_db()
    wsvc.ensure_member(world["ws"], world["eva"].user, WorkspaceMembership.EDITOR)
    bearer = turn_agent_tokens.issue(eva_turn, world["laptop"])["token"]
    payload = {"agent_slug": "hal", "origin": "api", "idempotency_key": uuid.uuid4().hex,
               "prompt": "and tell hal", "ownership": "managed"}
    r = Client().post("/api/harness/turns/", payload, content_type="application/json",
                      HTTP_AUTHORIZATION=f"Bearer {bearer}")
    assert r.status_code == 201, r.content
    made = Turn.objects.get(pk=r.json()["id"])
    assert made.origin_ref["on_behalf_of"]["email"] == JJ
    assert made.origin_ref["on_behalf_of"]["agent"] == "eva"


def test_a_send_into_another_session_carries_the_person(world):
    """The route an agent uses: a follow-up into an existing session."""
    target = Session.objects.create(workspace=world["ws"], agent=world["eva"], status=Session.ACTIVE)
    SessionParticipant.objects.create(session=target, user=world["hal"].user,
                                      role=SessionParticipant.EDITOR)
    bearer = _login(world, _turn(world))
    r = Client().post(f"/api/canopy-sessions/{target.pk}/send", {"text": "please re-run it"},
                      content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {bearer}")
    assert r.status_code == 200, r.content
    made = Turn.objects.get(pk=r.json()["turn_id"])
    assert made.origin_ref["on_behalf_of"]["email"] == JJ
    seen = who.describe(made)["on_behalf_of"]
    assert seen["user"]["email"] == JJ and seen["relationship"] == "owner"
    assert seen["via_agent"] == "hal"


def test_on_behalf_of_jonathan_the_pin_is_his_to_decide_and_recorded(world):
    turn = _turn(world)
    r = _dispatch(world, _login(world, turn), on_behalf_of=JJ)
    assert r.status_code == 201, r.content
    made = Turn.objects.get(pk=r.json()["id"])
    assert made.pinned_runner == world["cloud"]
    ob = made.origin_ref["on_behalf_of"]
    assert (ob["email"], ob["turn"], ob["agent"]) == (JJ, str(turn.pk), "hal")
    assert ob["decided"] == ["pin eva's turn to cloud-ec2-2"]
    assert made.initiator_user == world["hal"].user  # hal made the call; the record says for whom


def test_auto_in_jonathans_turn_is_requested_by_him(world):
    bearer = _login(world, _turn(world))
    r = _dispatch(world, bearer, turn_mode="auto")
    assert r.status_code == 201, r.content
    made = Turn.objects.get(pk=r.json()["id"])
    assert made.requested_turn_mode_by == world["jj"]  # the claim re-checks him, an admin of eva
    assert "run eva's turn auto" in made.origin_ref["on_behalf_of"]["decided"]


def test_it_is_judged_on_the_askers_access_not_lifted_past_it(world):
    """A colleague who administers neither eva nor the box: on their behalf, still no."""
    turn = _turn(world, by=world["colleague"])
    r = _dispatch(world, _login(world, turn), on_behalf_of="col@dimagi.com")
    assert r.status_code == 403 and "pinning eva's turn" in r.json()["detail"]


def test_an_agent_admin_asker_also_suffices(world):
    AgentAdmin.objects.create(agent=world["eva"], user=world["colleague"])
    turn = _turn(world, by=world["colleague"])
    assert _dispatch(world, _login(world, turn), on_behalf_of="col@dimagi.com").status_code == 201


@pytest.mark.parametrize("case,expect", [
    ("someone_else", "started by jj@dimagi.com, not"),
    ("stored_token", "stored token"),
    ("finished", "no longer running"),
    ("unverified", "not verified"),
    ("confined", "confined"),
])
def test_the_claim_is_checked_not_taken(world, case, expect):
    turn = _turn(world, assurance="widget" if case == "unverified" else "session")
    bearer = _login(world, turn)
    if case == "stored_token":
        bearer, _ = PersonalToken.create_for_user(user=world["hal"].user, label="canopy-pat")
    elif case == "finished":
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)  # login issued while it ran
    elif case == "confined":
        Turn.objects.filter(pk=turn.pk).update(capability="ask")
    who = "other@dimagi.com" if case == "someone_else" else JJ
    r = _dispatch(world, bearer, on_behalf_of=who)
    assert r.status_code == 403
    assert expect in r.json()["detail"] and "On-Behalf-Of refused" in r.json()["detail"]
    assert not Turn.objects.filter(agent=world["eva"]).exists()


def test_a_browser_session_cannot_claim_to_act_for_anyone(world):
    c = Client()
    c.force_login(world["colleague"])
    r = c.get("/api/me/", HTTP_X_CANOPY_ON_BEHALF_OF=JJ)
    assert r.status_code == 403 and "On-Behalf-Of refused" in r.json()["detail"]


def test_a_session_login_acts_for_whoever_sent_the_newest_message(world):
    session = Session.objects.create(workspace=world["ws"], agent=world["hal"], status=Session.ACTIVE)

    def message(by):
        Turn.objects.filter(chat_session=session).update(status=Turn.DONE)
        return _turn(world, by=by, agent=None, chat_session=session)

    bearer = _login(world, message(world["jj"]), session=session)
    message(world["jj"])  # Jonathan's newer message in the same chat: still him
    assert _dispatch(world, bearer, on_behalf_of=JJ).status_code == 201
    message(world["colleague"])  # then a colleague writes: it acts for them now, not him
    r = _dispatch(world, bearer, on_behalf_of=JJ)
    assert r.status_code == 403 and "col@dimagi.com" in r.json()["detail"]


def test_a_client_cannot_write_its_own_on_behalf_record(world):
    bearer, _ = PersonalToken.create_for_user(user=world["hal"].user, label="canopy-pat")
    r = _dispatch(world, bearer, runner_id=None,
                  origin_ref={"on_behalf_of": {"email": JJ, "user_id": world["jj"].pk}})
    assert r.status_code == 201, r.content
    assert "on_behalf_of" not in Turn.objects.get(pk=r.json()["id"]).origin_ref


def test_between_the_persons_messages_a_held_session_login_still_works_for_them(world):
    """A laptop session: the person's message has finished, the agent works on (a background task
    finishing, a follow-up it starts). While the session stays held on the runner its login was issued
    to, it still works for the person who sent the newest message; once released, for no one."""
    from apps.canopy_sessions.models import RunnerBinding

    session = Session.objects.create(workspace=world["ws"], agent=world["hal"], status=Session.ACTIVE)
    RunnerBinding.objects.create(session=session, runner=world["laptop"], session_key="hal-chat")
    turn = _turn(world, agent=None, chat_session=session)
    bearer = _login(world, turn, session=session)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    r = _dispatch(world, bearer, runner_id=None)
    assert r.status_code == 201, r.content
    assert Turn.objects.get(pk=r.json()["id"]).origin_ref["on_behalf_of"]["email"] == JJ
    RunnerBinding.objects.filter(session=session).update(runner=None)
    r = _dispatch(world, bearer, runner_id=None)
    assert r.status_code == 201, r.content
    assert "on_behalf_of" not in Turn.objects.get(pk=r.json()["id"]).origin_ref


# --- a trigger an agent sets up in someone's turn is that person's ---------------------------


def _schedule(bearer, slug="hal", **body):
    return Client().post(f"/api/agents/{slug}/schedules/",
                         {"name": "Daily findings", "prompt": "/hal:turn", "cron": "0 13 * * *", **body},
                         content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {bearer}")


def _fired(schedule):
    """The turn a slot of it makes, as the clock would stamp it."""
    from apps.harness import schedule_turns

    by = schedule_turns.schedule_initiator(schedule)
    return Turn(agent=schedule.agent, initiator_kind=by.kind, initiator_via=by.via, initiator_user=by.user)


def test_a_schedule_asked_for_in_a_persons_turn_is_theirs_and_says_the_agent_set_it_up(world):
    from apps.events.models import Event
    from apps.harness.models import AgentSchedule
    from apps.harness.turn_asker import accountable_person, asking_person

    r = _schedule(_login(world, _turn(world)))
    assert r.status_code == 201, r.content
    assert (r.json()["created_by_email"], r.json()["created_via_agent"]) == (JJ, "hal")
    assert r.json()["notice"] == ""
    made = AgentSchedule.objects.get(pk=r.json()["id"])
    assert (made.created_by, made.updated_by) == (world["jj"], world["hal"].user)
    # Its runs answer to the person, but the person did not ask for each run.
    assert accountable_person(_fired(made)) == world["jj"]
    assert asking_person(_fired(made)) is None
    assert Event.objects.filter(kind="agent.on_behalf.decided", summary__contains="Daily findings").exists()


def test_a_schedule_an_agent_sets_up_on_its_own_stays_its_own(world):
    from apps.harness.models import AgentSchedule

    own = world["hal"].user
    stored, _ = PersonalToken.create_for_user(user=own, label="canopy-pat")
    scheduled = _turn(world)
    Turn.objects.filter(pk=scheduled.pk).update(initiator_kind=who.SYSTEM, initiator_via="schedule:1")
    unverified = _turn(world, assurance="none")
    # Canopy waking a person's chat by itself (a wait that ended) is not that person asking.
    woken = _turn(world)
    Turn.objects.filter(pk=woken.pk).update(initiator_kind=who.SYSTEM, initiator_via="pr_watch",
                                            initiator_user=world["jj"])
    logins = [stored, *(_login(world, t) for t in (scheduled, unverified, woken))]
    for i, bearer in enumerate(logins):
        r = _schedule(bearer, name=f"own {i}")
        assert r.status_code == 201, r.content
        assert "No person answers for this trigger" in r.json()["notice"]     # told while it can still ask
        assert "file_approval" in r.json()["notice"]                          # and how: a yes, not a message
        assert r.json()["created_via_agent"] is None
        assert AgentSchedule.objects.get(pk=r.json()["id"]).created_by == own


def test_a_schedule_for_an_editor_is_bounded_by_them(world):
    """An editor's schedule runs manual on an agent they do not administer; having the agent
    set it up for them does not lift that."""
    from apps.harness import turn_mode
    from apps.harness.models import AgentSchedule

    r = _schedule(_login(world, _turn(world, by=world["colleague"])))
    assert r.json()["created_by_email"] == "col@dimagi.com"
    capped = turn_mode._accountable_cap(_fired(AgentSchedule.objects.get(pk=r.json()["id"])), world["hal"])
    assert capped is not None and capped.mode == "manual"


def test_someone_who_could_not_set_it_up_is_not_recorded_as_its_creator(world):
    """A trigger recorded to them would never fire (`triggers.refusal`)."""
    from apps.harness import triggers
    from apps.harness.models import AgentSchedule

    viewer = User.objects.create_user("v", "v@dimagi.com", "pw")
    wsvc.ensure_member(world["ws"], viewer, WorkspaceMembership.VIEWER)
    r = _schedule(_login(world, _turn(world, by=viewer)))
    assert r.status_code == 201, r.content
    made = AgentSchedule.objects.get(pk=r.json()["id"])
    assert (made.created_by, made.created_via_agent) == (world["hal"].user, None)
    assert triggers.refusal(made) is None


def test_asking_for_it_does_not_let_the_agent_set_up_more_than_it_may(world):
    """jj may set up an auto trigger; hal's own login may not, in jj's turn or out of it."""
    r = Client().post("/api/agents/hal/triggers/",
                      {"name": "auto", "prompt": "/hal:turn", "cron": "0 13 * * *", "turn_mode": "auto"},
                      content_type="application/json",
                      HTTP_AUTHORIZATION=f"Bearer {_login(world, _turn(world))}")
    assert r.status_code == 403, r.content


@pytest.mark.django_db(transaction=True)
def test_a_schedule_set_up_through_the_mcp_tool_is_the_persons_too(world):
    """The tool an agent actually calls: MCP notes its login without attaching the person."""
    from asgiref.sync import async_to_sync
    from fastmcp.server.auth import AccessToken
    from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

    from apps.mcp.server import mcp
    from apps.tokens.principal import resolve_bearer

    own = world["hal"].user
    bearer = _login(world, _turn(world))
    token_id = resolve_bearer(bearer).token.pk
    claims = {"sub": str(own.pk), "user_id": own.pk, "auth_method": "pat", "credential_type": "pat",
              "token_id": token_id}
    held = auth_context_var.set(AuthenticatedUser(
        AccessToken(token="t", client_id="c", scopes=["canopy:user"], claims=claims)))
    try:
        made = async_to_sync(mcp.call_tool)("create_schedule", {
            "slug": "hal", "workspace": world["ws"].slug, "name": "Daily findings",
            "prompt": "/hal:turn", "cron": "0 13 * * *"}).structured_content
    finally:
        auth_context_var.reset(held)
    assert (made["created_by_email"], made["created_via_agent"]) == (JJ, "hal")
