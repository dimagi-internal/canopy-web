"""An agent's stored canopy login, traded with a machine's signature for a short-lived one,
and the switch (`CANOPY_STORED_LOGIN_NEEDS_MACHINE`, off by default) that makes that trade
all the stored login opens (`apps/harness/machine_logins.py`, `apps/tokens/stored_login.py`).
"""
from __future__ import annotations

import datetime as dt
import time

import pytest
from canopy_sdk.jose import make_dpop_proof
from canopy_sdk.keys import header_jwk
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentCredentialRead
from apps.common import ticks
from apps.harness import device_keys, machine_logins, retirement, turn_asker
from apps.harness.models import MachineAgentToken, Runner, RunnerAssignment, RunnerDeviceKey
from apps.tokens import principal
from apps.tokens.models import AgentStoredLoginUse, PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

TRADE = "/api/agents/echo/machine-login"


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


class World:
    def __init__(self):
        self.owner = User.objects.create_user("olive", "olive@dimagi.com", "pw")
        self.ws = a_workspace()
        wsvc.ensure_member(self.ws, self.owner, WorkspaceMembership.OWNER)
        login = User.objects.create_user("echo-agent", "echo@dimagi-ai.com", "pw")
        self.agent = Agent.objects.create(slug="echo", name="Echo", workspace=self.ws, owner=self.owner, user=login)
        self.stored, self.stored_row = PersonalToken.create_for_user(user=login, label="canopy-pat", ttl_days=0)
        self.box, self.key, self.key_row = self.machine("box", serves=True)

    def machine(self, name, *, serves, status=RunnerDeviceKey.ACTIVE):
        box = Runner.objects.create(name=name, kind=Runner.CLOUD, owner=self.owner, workspace=self.ws,
                                    status=Runner.ONLINE, last_heartbeat_at=timezone.now(), capabilities={})
        if serves:
            RunnerAssignment.objects.create(agent=self.agent, runner=box, rank=0)
        key = ec.generate_private_key(ec.SECP256R1())
        row = RunnerDeviceKey.objects.create(
            runner=box, jkt=device_keys.thumbprint(header_jwk(key)), public_jwk=header_jwk(key),
            kind="secure-enclave", status=status)
        return box, key, row

    def proof(self, key=None, htm="POST", htu=f"http://testserver{TRADE}", now=None) -> str:
        return make_dpop_proof(key or self.key, htm, htu, now=now)

    def trade(self, bearer=None, proof=None, **signing):
        """POST the trade; `proof=""` sends none."""
        headers = {"HTTP_AUTHORIZATION": f"Bearer {bearer or self.stored}"}
        if proof != "":
            headers["HTTP_DPOP"] = proof or self.proof(**signing)
        return Client().post(TRADE, **headers)

    def login(self) -> str:
        r = self.trade()
        assert r.status_code == 201, r.content
        return r.json()["token"]


@built_once
def world():
    return World()


def _me(raw):
    return Client().get("/api/me/", HTTP_AUTHORIZATION=f"Bearer {raw}").status_code


# ---- the trade --------------------------------------------------------------------------

def test_the_stored_login_and_an_approved_machine_get_a_short_login(world):
    r = world.trade()
    assert r.status_code == 201, r.content
    body = r.json()
    assert (body["agent_slug"], body["machine"]) == ("echo", "box")
    row = MachineAgentToken.objects.get()
    assert (row.runner, row.device_key, row.agent) == (world.box, world.key_row, world.agent)
    assert row.token.user == world.agent.user
    assert row.token.expires_at <= timezone.now() + machine_logins.TTL
    assert _me(body["token"]) == 200
    assert AgentCredentialRead.objects.filter(agent=world.agent, runner=world.box,
                                              name=machine_logins.READ_NAME).exists()


@pytest.mark.parametrize("how", ["none", "wrong-url", "wrong-method", "stale"])
def test_no_good_proof_gets_nothing(world, how):
    r = {
        "none": lambda: world.trade(proof=""),
        "wrong-url": lambda: world.trade(htu="http://testserver/api/agents/echo/credentials/resolve"),
        "wrong-method": lambda: world.trade(htm="GET"),
        "stale": lambda: world.trade(now=int(time.time()) - 3600),
    }[how]()
    assert r.status_code == 401 and "device_proof_required" in r.json()["detail"]
    assert not MachineAgentToken.objects.exists()


def test_a_proof_works_once(world):
    proof = world.proof()
    assert world.trade(proof=proof).status_code == 201
    assert world.trade(proof=proof).status_code == 401


def test_only_an_approved_key_of_a_machine_that_may_hold_the_agent(world):
    _, stranger, _ = world.machine("elsewhere", serves=False)
    _, pending, _ = world.machine("new", serves=True, status=RunnerDeviceKey.PENDING)
    for key in (stranger, pending, ec.generate_private_key(ec.SECP256R1())):
        assert world.trade(key=key).status_code == 401
    assert not MachineAgentToken.objects.exists()


def test_only_this_agents_stored_login_may_be_traded(world):
    """A good machine signature is not enough: a person's token, another agent's stored
    login and a login already issued to a machine all get nothing."""
    person, _ = PersonalToken.create_for_user(user=world.owner, label="mine", ttl_days=1)
    other_user = User.objects.create_user("hal-agent", "hal@dimagi-ai.com", "pw")
    Agent.objects.create(slug="hal", name="Hal", workspace=world.ws, owner=world.owner, user=other_user)
    other, _ = PersonalToken.create_for_user(user=other_user, label="canopy-pat", ttl_days=0)
    for bearer in (person, other, world.login()):
        assert world.trade(bearer=bearer).status_code == 404
    assert MachineAgentToken.objects.count() == 1


# ---- when it ends -----------------------------------------------------------------------

def test_revoking_the_machines_key_ends_its_logins_and_no_other_machines(world):
    mine = world.login()
    _, key2, _ = world.machine("box-2", serves=True)
    theirs = world.trade(key=key2).json()["token"]
    device_keys.revoke(world.key_row, by=world.owner)
    assert _me(mine) == 401 and _me(theirs) == 200


def test_retiring_the_machine_ends_its_logins(world):
    raw = world.login()
    retirement._remove([world.box.pk])
    assert _me(raw) == 401


def test_a_machine_that_no_longer_stands_for_the_agent_loses_its_login(world):
    """The off-request sweep asks what the issue asked: an approved key, on a runner that serves the agent."""
    raw = world.login()
    _, key2, row2 = world.machine("box-2", serves=True)
    unapproved = world.trade(key=key2).json()["token"]
    box3, key3, _ = world.machine("box-3", serves=True)
    unrouted = world.trade(key=key3).json()["token"]
    assert machine_logins.revoke_stale() == 0
    RunnerDeviceKey.objects.filter(pk=row2.pk).update(status=RunnerDeviceKey.PENDING)
    RunnerAssignment.objects.filter(runner=box3).delete()
    assert machine_logins.revoke_stale() == 2
    assert (_me(raw), _me(unapproved), _me(unrouted)) == (200, 401, 401)
    assert machine_logins.revoke_stale() == 0


def test_the_sweep_runs_on_the_off_request_clock():
    assert ticks.jobs()["harness.machine_logins"].interval() == 60


# ---- what canopy says about it ---------------------------------------------------------

def test_canopy_knows_which_machine_a_signed_login_came_from(world):
    world.login()
    tok = MachineAgentToken.objects.get().token
    facts = turn_asker.login_facts(world.agent.user, principal.credential("pat", tok.pk, tok.label))
    assert facts == {"kind": "machine", "runner": "box"}


def test_the_uses_recorded_are_what_the_switch_would_refuse(world):
    raw = world.login()      # the trade itself
    _me(raw)                 # and a signed-for login
    assert not AgentStoredLoginUse.objects.exists()
    _me(world.stored)
    assert AgentStoredLoginUse.objects.get().token == world.stored_row


# ---- the switch ------------------------------------------------------------------------

def test_off_by_default_the_stored_login_works_as_before(world, settings):
    assert settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE == []
    assert _me(world.stored) == 200


@pytest.mark.parametrize("agents", [["echo"], ["*"]])
def test_switched_on_the_stored_login_opens_only_the_trade(world, settings, agents):
    settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE = agents
    r = Client().get("/api/me/", HTTP_AUTHORIZATION=f"Bearer {world.stored}")
    assert r.status_code == 403 and "machine-login" in r.json()["detail"]
    # Every other entry point (MCP, sockets, git) asks the resolver, which has no such token.
    assert principal.resolve_bearer(world.stored, accept={principal.PAT}) is None
    assert Client().get(TRADE, HTTP_AUTHORIZATION=f"Bearer {world.stored}").status_code == 403
    raw = world.login()
    assert _me(raw) == 200
    assert principal.resolve_bearer(raw, accept={principal.PAT}) is not None


def test_a_refused_use_is_recorded_and_logged_without_the_login(world, settings, caplog):
    settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE = ["echo"]
    with caplog.at_level("WARNING", logger="apps.tokens.stored_login"):
        assert _me(world.stored) == 403
    use = AgentStoredLoginUse.objects.get()
    assert (use.last_status, use.token) == (403, world.stored_row) and "me" in use.route
    (line,) = [r.getMessage() for r in caplog.records if "stored-login refused" in r.getMessage()]
    assert "echo@dimagi-ai.com GET" in line and world.stored not in line


def test_switched_on_for_one_agent_it_touches_nobody_else(world, settings):
    settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE = ["hal"]
    assert _me(world.stored) == 200
    settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE = ["*"]
    person, _ = PersonalToken.create_for_user(user=world.owner, label="mine", ttl=dt.timedelta(days=1))
    assert _me(person) == 200
