"""A runner fleet and the agents it runs (`apps/harness/fleet_agents.py`, the fleet page's
Agents section), and the rule that ONE approval covers the whole fleet.

The rules these hold:
- a person's grant of an agent's vault key to ONE member reaches every other live member
  of that tree at once, the standby machines too, with no tick in between, and the tree
  keeps its own copy, so a machine that joins later has the key from its first minute;
- the copy goes only to a key the agent's vault lets hold one, exactly as a grant would;
- `GET /api/harness/runner-fleets/{id}/agents` lists the agents routed to the fleet,
  says which are waiting and which one key to wrap to, and is the owner's only;
- the security page shows a fleet as one row (a key carries its fleet).
"""
from __future__ import annotations

import base64
import os
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.test import Client, TestCase

from apps.agents.credentials import zk
from apps.agents.models import Agent, AgentVaultWrap
from apps.harness import fleets
from apps.harness.models import Runner, RunnerAssignment, RunnerDeviceKey, RunnerFleet
from apps.passkeys.models import UserVaultKeyset
from tests.fixtures.runner_fleets import ECDH, FLEETS, FakeAws, approved_fleet, join_as_member, runner_jwk
from tests.fixtures.runner_invitations import make_org

pytestmark = [pytest.mark.django_db]

I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"
I3 = "i-0aaaaaaaaaaaaaaa3"
I4 = "i-0bbbbbbbbbbbbbbb4"


def _b64(n: int, first: bytes = b"") -> str:
    raw = first + os.urandom(n - len(first))
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _wrap() -> dict:
    """A device wrap of the right shape (canopy-web only checks shapes)."""
    return {"alg": "ecdh-es", "epk": _b64(65, b"\x04"), "n": _b64(12), "ct": _b64(48)}


@pytest.fixture
def org():
    return make_org()


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(fleets, "get", lambda region: fake)
    return fake


def _member(sts, aws, instance) -> tuple[Runner, RunnerDeviceKey]:
    aws.add(instance)
    cache.clear()
    res = join_as_member(sts, instance, runner_jwk())
    assert res.status_code == 201, res.content
    runner = Runner.objects.get(pk=res.json()["runner_id"])
    return runner, RunnerDeviceKey.objects.get(pk=res.json()["device_keys"][runner.name])


@pytest.fixture
def world(org, sts, aws):
    fleet = approved_fleet(org)
    one, k1 = _member(sts, aws, I1)
    two, k2 = _member(sts, aws, I2)
    spare, k3 = _member(sts, aws, I3)
    Runner.objects.filter(pk=spare.pk).update(power=Runner.POWER_STOPPED)  # a standby machine
    ada = Agent.objects.create(slug="ada", name="Ada", workspace=org["ws"], owner=org["user"])
    RunnerAssignment.objects.create(agent=ada, runner=one, rank=0)
    fleets.sync_routing(fleet, list(fleet.members.all()))  # routed as the fleet: every member
    # Ada has a vault key (kv 1), and jj holds a copy of it.
    Agent.objects.filter(pk=ada.pk).update(zk_kv=1)
    ada.refresh_from_db()
    UserVaultKeyset.objects.create(user=org["user"], public_jwk=ECDH, seals=[])
    AgentVaultWrap.objects.create(agent=ada, kv=1, kind=AgentVaultWrap.MEMBER, user=org["user"], wrap=_wrap())
    return {"org": org, "fleet": fleet, "ada": ada, "keys": [k1, k2, k3], "spare": spare}


def _grant(world, key, wrap=None) -> dict:
    wrap = wrap or _wrap()
    # The copy reaches the rest of the fleet once the grant has committed.
    with TestCase.captureOnCommitCallbacks(execute=True):
        zk.add_wraps(world["ada"], kv=1, user=world["org"]["user"],
                     wraps=[SimpleNamespace(kind="device", target=str(key.pk), wrap=wrap)])
    return wrap


def _held(agent, keys) -> dict:
    return {w.device_key_id: w.wrap for w in AgentVaultWrap.objects.filter(
        agent=agent, kv=agent.zk_kv, kind=AgentVaultWrap.DEVICE, device_key__in=keys)}


def test_every_member_is_pending_until_one_is_given_access(world):
    pending = {p["target"] for p in zk.pending_targets(world["ada"]) if p["kind"] == "device"}
    assert pending == {str(k.pk) for k in world["keys"]}


def test_one_approval_reaches_every_machine_at_once_the_standby_one_too(world):
    k1, k2, k3 = world["keys"]
    wrap = _grant(world, k1)
    # No tick in between: the same ciphertext is on every member, the stopped one included.
    assert _held(world["ada"], world["keys"]) == {k1.pk: wrap, k2.pk: wrap, k3.pk: wrap}
    assert not [p for p in zk.pending_targets(world["ada"]) if p["kind"] == "device"]
    # And the fleet keeps its own copy, keyed by Ada's vault.
    vault = world["ada"].vault
    assert RunnerFleet.objects.get(pk=world["fleet"].pk).vault_wraps[str(vault.pk)] == {"kv": 1, "wrap": wrap}


def test_a_machine_that_joins_later_has_the_key_from_its_first_minute(world, sts, aws):
    wrap = _grant(world, world["keys"][0])
    _, k4 = _member(sts, aws, I4)
    assert _held(world["ada"], [k4]) == {k4.pk: wrap}


def test_the_copy_survives_every_member_that_held_it(world, sts, aws):
    wrap = _grant(world, world["keys"][0])
    for iid in (I1, I2, I3):
        del aws.instances[iid]
    fleets.tick()
    assert not AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE, device_key__in=world["keys"]).exists()
    _, k4 = _member(sts, aws, I4)
    assert _held(world["ada"], [k4]) == {k4.pk: wrap}


def test_the_copy_goes_only_to_a_member_that_may_hold_the_agents_key(world):
    # A member taken off Ada (its own runner's routing switched off) is not given Ada's key.
    k1, k2, _ = world["keys"]
    fleet = world["fleet"]
    RunnerAssignment.objects.filter(runner=k2.runner).delete()
    fleet.routing = {}
    fleet.save(update_fields=["routing"])
    _grant(world, k1)
    assert k2.pk not in _held(world["ada"], world["keys"])


def test_a_rotated_key_does_not_carry_the_old_copy(world):
    _grant(world, world["keys"][0])
    Agent.objects.filter(pk=world["ada"].pk).update(zk_kv=2)
    AgentVaultWrap.objects.all().delete()
    fleet = RunnerFleet.objects.get(pk=world["fleet"].pk)
    fleets.refresh_wraps(fleet)
    assert not AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE).exists()


# ---- the fleet page's Agents section ---------------------------------------------------

def _agents(world, client=None):
    res = (client or world["org"]["browser"]).get(f"{FLEETS}{world['fleet'].pk}/agents")
    assert res.status_code == 200, res.content
    return {r["slug"]: r for r in res.json()}


def test_an_agent_waiting_on_the_fleet_names_one_key_to_give_access_to(world):
    row = _agents(world)["ada"]
    assert row["status"] == "waiting" and row["can_give"] is True
    assert row["key"] == str(world["keys"][0].pk)  # one in service, not the standby machine
    assert "every machine" in row["detail"]
    _grant(world, world["keys"][0])
    assert _agents(world)["ada"]["status"] == "ready"


def test_someone_without_a_copy_is_told_who_can_give_access(world):
    AgentVaultWrap.objects.filter(kind=AgentVaultWrap.MEMBER).delete()
    row = _agents(world)["ada"]
    assert row["status"] == "needs_person" and row["can_give"] is False
    assert "no copy" in row["detail"]


def test_only_the_fleets_owner_reads_its_agents(world):
    from django.contrib.auth import get_user_model

    other = get_user_model().objects.create_user(username="mallory", email="m@example.com")
    c = Client()
    c.force_login(other)
    assert c.get(f"{FLEETS}{world['fleet'].pk}/agents").status_code == 404


def test_a_fleet_members_key_says_which_fleet_on_the_security_page(world):
    rows = world["org"]["browser"].get("/api/runner-device-keys/").json()
    fleet_rows = [r for r in rows if r["fleet"]]
    assert fleet_rows and {r["fleet"]["name"] for r in fleet_rows} == {"dimagi"}
    assert fleet_rows[0]["fleet"]["machines"] == 3 and fleet_rows[0]["fleet"]["standby"] == 1


def test_a_fleet_machine_waiting_on_an_admin_is_sent_to_the_fleets_agents(world):
    from apps.agents import alerts_vault_key

    k1 = world["keys"][0]
    path = alerts_vault_key.give_path(k1, world["ada"])
    assert path == f"/w/{world['fleet'].workspace_id}/settings/topology/fleets/{world['fleet'].pk}#agents"


# ---- an agent whose vault has no key yet (kv 0) ------------------------------------------
#
# Each secret is sealed straight to the people and machines that could read it when it was
# saved. No keeper can pass on a key that does not exist, so the page must not say one will;
# Give access (which makes the key from the giver's own copy of every secret) is offered only
# to someone every secret was sealed to.

def _no_key(world, recipients: list[tuple[str, str, dict]]):
    from apps.agents.credentials.zk_seal import seal_to
    from apps.agents.models import AgentCredential

    ada = world["ada"]
    Agent.objects.filter(pk=ada.pk).update(zk_kv=0)
    AgentVaultWrap.objects.all().delete()
    ada.refresh_from_db()
    AgentCredential.objects.create(agent=ada, name="API_TOKEN", value_zk=seal_to(
        "not-a-real-secret", agent_id=ada.pk, name="API_TOKEN", kv=0, recipients=recipients))


def _as_member(world):
    return ("member", str(world["org"]["user"].pk), ECDH)


def test_a_vault_with_no_key_is_never_said_to_be_passed_on_by_a_keeper(world, monkeypatch):
    _no_key(world, [_as_member(world)])
    # Even where the fleet is approved for the organisation's vaults (a keeper's route).
    monkeypatch.setattr(zk, "wrap_route", lambda agent, key: "keeper")
    monkeypatch.setattr(zk, "chartered", lambda agent, key: True)
    row = _agents(world)["ada"]
    assert row["status"] == "no_key"
    assert "keeper passes it" not in row["detail"]
    assert "No one has set up ada's vault key yet" in row["detail"]


def test_someone_every_secret_was_sealed_to_may_set_the_key_up(world):
    _no_key(world, [_as_member(world)])
    row = _agents(world)["ada"]
    assert row["status"] == "no_key" and row["can_give"] is True
    assert row["key"] == str(world["keys"][0].pk)


def test_without_a_vault_key_of_your_own_you_are_told_who_can_set_it_up(world):
    _no_key(world, [_as_member(world)])
    UserVaultKeyset.objects.filter(user=world["org"]["user"]).delete()
    row = _agents(world)["ada"]
    assert row["status"] == "no_key" and row["can_give"] is False
    email = world["org"]["user"].email
    assert row["granters"] == [email] and email in row["detail"]


def test_no_button_for_a_secret_the_caller_cannot_open(world):
    from django.contrib.auth import get_user_model

    stranger = get_user_model().objects.create_user(username="sealer", email="sealer@example.com")
    _no_key(world, [("member", str(stranger.pk), ECDH)])
    row = _agents(world)["ada"]
    # Clicking would fail in the browser before anything is written; it is not offered.
    assert row["status"] == "no_key" and row["can_give"] is False and row["granters"] == []
    assert "saves its secrets again" in row["detail"]


def test_a_secret_sealed_to_the_fleets_key_is_ready_without_a_vault_key(world):
    _no_key(world, [_as_member(world), ("device", world["keys"][0].ecdh_jkt, ECDH)])
    assert _agents(world)["ada"]["status"] == "ready"


def test_a_grant_hands_on_only_the_vault_it_wrote_to(world):
    # Bob's copy sits on one member, not yet handed on (the tick's job). A grant of Ada does
    # the work for Ada alone: its cost does not grow with what else the fleet holds.
    k1, k2, k3 = world["keys"]
    org = world["org"]
    bob = Agent.objects.create(slug="bob", name="Bob", workspace=org["ws"], owner=org["user"])
    RunnerAssignment.objects.create(agent=bob, runner=k1.runner, rank=0)
    fleets.sync_routing(world["fleet"], list(world["fleet"].members.all()))
    Agent.objects.filter(pk=bob.pk).update(zk_kv=1)
    bob.refresh_from_db()
    bob_wrap = _wrap()
    AgentVaultWrap.objects.create(agent=bob, kv=1, kind=AgentVaultWrap.DEVICE, device_key=k1, wrap=bob_wrap)
    ada_wrap = _grant(world, k1)
    assert _held(world["ada"], world["keys"]) == {k1.pk: ada_wrap, k2.pk: ada_wrap, k3.pk: ada_wrap}
    assert _held(bob, world["keys"]) == {k1.pk: bob_wrap}
    # The fleet's own pass hands on every vault.
    fleets.refresh_wraps(world["fleet"])
    assert _held(bob, world["keys"]) == {k1.pk: bob_wrap, k2.pk: bob_wrap, k3.pk: bob_wrap}
