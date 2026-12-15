"""A runner fleet is ONE choice where a chat is started or moved
(`placement.fleet_member_for`): the server picks the machine by the fleet's own rules,
the chat stays on it, and the session and the runner reads say which fleet and machine.

The rules these hold:
- a chat started on the fleet goes to a machine in service, the least loaded; never a
  spare, a machine being deleted or one leaving, and never one that is offline;
- no machine in service is a 422, not a chat that waits for nothing;
- the first send picks again if the machine left service after the chat was made;
- a transfer onto the fleet never picks the machine the session is already on;
- the session says its fleet and machine, from its current runner;
- the runner list and the agent's pinnable runners carry what a picker groups by.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness import fleets
from apps.harness.models import Runner, RunnerFleet, RunnerLeave, Turn
from tests.fixtures.runner_fleets import ECDH, FLEETS, GROUP, ROLE
from tests.fixtures.runner_invitations import _pat_client, make_org

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("fresh_cache")]

I1, I2, I3 = "i-0728ee16060fbf524", "i-064104f5fb1d50fe9", "i-022d62f0457d97855"
SESSIONS = "/api/canopy-sessions/"


@pytest.fixture
def org():
    return make_org()


@pytest.fixture
def fleet(org) -> RunnerFleet:
    body = {"name": "dimagi-fleet-1", "workspace": "connect", "role_arn": ROLE, "group_name": GROUP,
            "ecdh_public_jwk": ECDH, "min_members": 1, "max_members": 3, "member_turns": 2}
    res = _pat_client(org["pat"]).post(FLEETS, data=body, content_type="application/json")
    assert res.status_code == 201, res.content
    assert org["browser"].post(f"/api/harness/runner-invitations/{res.json()['id']}/approve").status_code == 200
    return RunnerFleet.objects.get(name="dimagi-fleet-1")


@pytest.fixture
def agent(org):
    return Agent.objects.create(slug="echo", name="Echo", workspace=org["ws"], owner=org["user"])


def _member(fleet, instance, *, power=Runner.POWER_ON, online=True):
    now = timezone.now()
    return Runner.objects.create(
        name=fleets.member_name(fleet, instance), kind=Runner.CLOUD, owner=fleet.owner,
        workspace=fleet.workspace, fleet=fleet, instance_id=instance, credential_set=fleet.credential_set,
        power=power, power_changed_at=now - dt.timedelta(hours=2),
        status=Runner.ONLINE if online else Runner.DISCONNECTED,
        last_heartbeat_at=now if online else now - dt.timedelta(hours=1),
        capabilities={"sessions": True})


def _busy(runner, agent, key):
    Turn.objects.create(agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key,
                        status=Turn.RUNNING, claimed_by=runner)


def _start(org, fleet, **extra):
    return org["browser"].post(SESSIONS, data={"agent_slug": "echo", "fleet_id": str(fleet.pk), **extra},
                               content_type="application/json")


def test_a_chat_on_the_fleet_goes_to_the_least_loaded_machine_in_service(org, fleet, agent):
    one, two = _member(fleet, I1), _member(fleet, I2)
    _member(fleet, I3, power=Runner.POWER_STOPPED)  # a spare: never picked
    _busy(one, agent, "busy")
    res = _start(org, fleet)
    assert res.status_code == 200, res.content
    session = Session.objects.get(pk=res.json()["id"])
    assert session.metadata["requested_runner_id"] == str(two.pk)
    assert session.metadata["requested_fleet_id"] == str(fleet.pk)
    # Until it is bound it starts "on the fleet", whichever machine that is.
    assert res.json()["requested_runner_name"] == "dimagi-fleet-1"


def test_a_leaving_or_offline_machine_is_never_picked(org, fleet, agent):
    one, three = _member(fleet, I1), _member(fleet, I3)
    _member(fleet, I2, online=False)
    RunnerLeave.objects.create(runner=three, to_runner=one, started_by=org["user"])
    _busy(one, agent, "busy")  # the other two would be less loaded
    res = _start(org, fleet)
    assert res.status_code == 200, res.content
    assert Session.objects.get(pk=res.json()["id"]).metadata["requested_runner_id"] == str(one.pk)


def test_a_fleet_with_no_machine_in_service_is_refused(org, fleet, agent):
    _member(fleet, I1, power=Runner.POWER_STOPPED)
    res = _start(org, fleet)
    assert res.status_code == 422
    assert "fleet" in res.json()["detail"]


def test_the_first_send_picks_again_when_the_machine_left_service(org, fleet, agent):
    one = _member(fleet, I1)
    session = Session.objects.get(pk=_start(org, fleet).json()["id"])
    two = _member(fleet, I2)
    Runner.objects.filter(pk=one.pk).update(power=Runner.POWER_STOPPED)
    from apps.canopy_sessions import placement

    session.refresh_from_db()
    assert placement._resolve_placement(session, None, user=org["user"]).pk == two.pk


def test_a_transfer_onto_the_fleet_picks_another_machine(org, fleet, agent):
    one, two = _member(fleet, I1), _member(fleet, I2)
    _busy(two, agent, "busy")  # still the only other machine
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=agent)
    RunnerBinding.objects.create(session=session, runner=one, session_key="abc", host="h")
    from apps.canopy_sessions import placement

    assert placement.fleet_member_for(session, fleet.pk, exclude=one.pk).pk == two.pk
    assert placement.fleet_member_for(session, fleet.pk, exclude=two.pk).pk == one.pk


def test_the_session_says_its_fleet_and_machine(org, fleet, agent):
    one = _member(fleet, I1)
    session = Session.objects.create(workspace=org["ws"], created_by=org["user"], agent=agent)
    RunnerBinding.objects.create(session=session, runner=one, session_key="abc", host="h")
    body = org["browser"].get(f"{SESSIONS}{session.pk}").json()
    assert body["runner_fleet"] == {"id": str(fleet.pk), "name": "dimagi-fleet-1", "workspace": "connect",
                                    "instance_id": I1, "tree": "connect"}
    # A replacement moves the binding: the session follows its current runner.
    two = _member(fleet, I2)
    RunnerBinding.objects.filter(session=session).update(runner=two)
    assert org["browser"].get(f"{SESSIONS}{session.pk}").json()["runner_fleet"]["instance_id"] == I2


def test_the_runner_list_says_fleet_tree_and_leaving(org, fleet):
    one, two = _member(fleet, I1), _member(fleet, I2)
    RunnerLeave.objects.create(runner=two, to_runner=one, started_by=org["user"])
    rows = {r["id"]: r for r in org["browser"].get("/api/harness/runners/").json()}
    assert rows[str(one.pk)]["fleet_id"] == str(fleet.pk)
    assert rows[str(one.pk)]["fleet_workspace"] == "connect"
    assert rows[str(one.pk)]["fleet_tree"] == "connect"
    assert (rows[str(one.pk)]["leaving"], rows[str(two.pk)]["leaving"]) == (False, True)


def test_the_pinnable_runners_say_which_machines_take_a_chat(org, fleet, agent):
    one, two = _member(fleet, I1), _member(fleet, I2, power=Runner.POWER_STOPPED)
    rows = {r["runner_id"]: r for r in
            org["browser"].get("/api/agents/echo/pinnable-runners?workspace=connect").json()}
    assert rows[str(one.pk)]["fleet_id"] == str(fleet.pk)
    assert rows[str(one.pk)]["fleet_name"] == "dimagi-fleet-1"
    assert rows[str(one.pk)]["in_service"] is True
    assert rows[str(two.pk)]["in_service"] is False
