"""What an agent's readiness check is told besides what the agent is made of (`apps/agents/facts.py`): the connected
tools it can write with, and whether people wait for coaching it does not give. For the agent and its admins only."""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model

from apps.canopy_sessions.models import CoachingOptIn, CoachingRole
from apps.connections import api_salesforce, salesforce_tools
from apps.connections.models import ConnectionGrant
from apps.harness.models import AgentSchedule, Runner, RunnerDrill
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.accounts import logged_in
from tests.fixtures.connection_calls import TokensWorld

pytestmark = pytest.mark.django_db

CANOPY = "plugin_canopy_canopy-web"


@pytest.fixture
def world(db):
    w = TokensWorld()
    login = get_user_model().objects.create_user(username="eva", email="eva@dimagi-ai.com")
    w.eva.user = login
    w.eva.save(update_fields=["user"])
    WorkspaceMembership.objects.get_or_create(user=login, workspace=w.eva.workspace,
                                              defaults={"role": WorkspaceMembership.EDITOR})
    w.conn = w.shared(w.evas(), agents=[w.eva, w.echo])
    return w


def _facts(user, slug):
    r = logged_in(user).get(f"/api/agents/{slug}/runtime")
    assert r.status_code == 200, r.content
    return r.json()["facts"]


def test_the_connected_tools_that_write_are_named_as_the_agent_sees_them(world):
    tools = _facts(world.eva.user, "eva")["write_tools"][CANOPY]
    assert {"salesforce_create_record", "salesforce_update_record", "salesforce_delete_record"} <= set(tools)
    assert "salesforce_query" not in tools


def test_a_connection_lent_to_read_only_names_no_tool_that_writes(world):
    from apps.agents import facts

    ConnectionGrant.objects.filter(connection=world.conn, agent=world.echo).update(tool_classes=["read"])
    assert facts.for_its_check(world.echo)["write_tools"] == {}
    ConnectionGrant.objects.filter(connection=world.conn, agent=world.echo).update(tool_classes=["read", "change"])
    given = facts.for_its_check(world.echo)["write_tools"][CANOPY]
    assert "salesforce_update_record" in given and "salesforce_delete_record" not in given


def test_every_salesforce_route_that_writes_is_named():
    writes = {op.view_func.__name__ for view in api_salesforce.router.path_operations.values()
              for op in view.operations if set(op.methods) != {"GET"}}
    assert set(salesforce_tools.WRITE_TOOLS) == writes


def test_a_plain_member_is_told_neither(world):
    member = get_user_model().objects.create_user(username="mem", email="mem@dimagi.com")
    WorkspaceMembership.objects.create(user=member, workspace=world.eva.workspace, role=WorkspaceMembership.VIEWER)
    said = _facts(member, "eva")
    assert said["write_tools"] is None and said["coaching"] is None


@pytest.fixture
def coached(world):
    person = get_user_model().objects.create_user(username="ana", email="ana@dimagi.com")
    ws = world.eva.workspace
    WorkspaceMembership.objects.create(user=person, workspace=ws, role=WorkspaceMembership.VIEWER)
    CoachingRole.objects.create(workspace=ws, agent=world.eva)
    world.person = person
    return world


def test_people_waiting_for_a_coach_with_no_schedule(coached):
    me = coached.eva.user
    assert _facts(me, "eva")["coaching"] == {"people_waiting": False, "schedule_problem": _none_scheduled()}
    CoachingOptIn.objects.create(user=coached.person, set_by=coached.person)
    assert _facts(me, "eva")["coaching"]["people_waiting"] is True
    row = AgentSchedule.objects.create(agent=coached.eva, name="Coaching", prompt="/canopy:coach", cron="0 9 * * 1",
                                       created_by=coached.person)
    assert _facts(me, "eva")["coaching"] == {"people_waiting": True, "schedule_problem": ""}
    AgentSchedule.objects.filter(pk=row.pk).update(enabled=False)
    assert "switched off" in _facts(me, "eva")["coaching"]["schedule_problem"]
    AgentSchedule.objects.filter(pk=row.pk).update(enabled=True, created_by=me)
    assert "own login" in _facts(me, "eva")["coaching"]["schedule_problem"]


def _none_scheduled():
    from apps.contacts import coaching_pass

    return coaching_pass.NOT_SCHEDULED


def test_an_agent_that_coaches_nobody_has_no_coaching_to_check(world):
    assert _facts(world.eva.user, "eva")["coaching"] is None


def test_the_person_sees_that_their_coach_gives_no_coaching(coached):
    def said():
        r = logged_in(coached.person).get("/api/people/me/session-reviewers/")
        assert r.status_code == 200, r.content
        return [c["not_running"] for c in r.json()["coaches"]]

    assert said() == [coached_words("schedule")]
    AgentSchedule.objects.create(agent=coached.eva, name="Coaching", prompt="/canopy:coach", cron="0 9 * * 1",
                                 created_by=coached.person)
    assert said() == [""]
    box = Runner.objects.create(name="box", owner=coached.person, kind=Runner.CLOUD) if not Runner.objects.exists() \
        else Runner.objects.first()
    drill = RunnerDrill.objects.create(runner=box, agent=coached.eva, outcome="warn", finished_at=_now(),
                                       checks=[{"name": "Coaching", "level": "problem", "detail": "x", "owner": "agent"}])
    assert said() == [coached_words("settings")]
    drill.checks = [{"name": "Coaching", "level": "ok", "detail": "x", "owner": "agent"}]
    drill.save(update_fields=["checks"])
    assert said() == [""]


def coached_words(which):
    from apps.contacts import coaching_pass

    return {"schedule": coaching_pass.SAY_NO_SCHEDULE, "settings": coaching_pass.SAY_HELD}[which]


def _now():
    from django.utils import timezone

    return timezone.now()
