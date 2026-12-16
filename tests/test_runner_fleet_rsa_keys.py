"""A fleet's RSA-4096 key (`apps/harness/fleet_rsa.py`; crypto agility, docs/architecture/vault-crypto.md
§ A machine's keys; operator steps: docs/runbooks/runner-rsa-keys.md).

The rules these hold:
- a fleet (or tree) asked for with an RSA key has it approved by its one approval, and
  every member's key carries it: `aws-kms` on a member's own instance key, `kms-broker`
  on a member runner's key;
- an RSA key added to an approved fleet or tree waits for one approval, by whoever
  approves those machines, from a browser behind a passkey; its members keep their
  approved ECDH key meanwhile and their RSA key waits; approving reaches every member;
- a tree's RSA key is never the fleet's or another tree's;
- a fleet with NO RSA key is exactly as before: no member carries one, charters sign
  and verify the same statement;
- a holder's RSA copy of a vault key goes only to a member that can open it.
"""
from __future__ import annotations

import base64

import pytest
from canopy_sdk.keys import header_jwk
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from django.core.cache import cache
from django.test import Client

from apps.common import crypto_registry
from apps.harness import device_keys, fleet_charters, fleet_rsa, fleets
from apps.harness.models import Runner, RunnerFleet, RunnerFleetTree
from apps.passkeys.testing import grant_step_up
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.runner_fleets import ECDH, FLEETS, GROUP, ROLE, FakeAws, assumed
from tests.fixtures.runner_invitations import PAIR, PAIR_HTU, _pat_client, _proof, make_org

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("fresh_cache")]

I1, I2 = "i-0123456789abcdef0", "i-0fedcba9876543210"


def _rsa_jwk(key) -> dict:
    nums = key.public_key().public_numbers()
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    return {"kty": "RSA", "n": b64u(nums.n.to_bytes(512, "big")), "e": b64u(nums.e.to_bytes(3, "big"))}


@pytest.fixture(scope="module")
def rsa_keys():
    """Three RSA-4096 public keys for the whole module (the fleet's, a tree's, another):
    generating one takes a second or more."""
    return [_rsa_jwk(rsa.generate_private_key(public_exponent=65537, key_size=4096)) for _ in range(3)]


def _ec_jwk():
    return device_keys.normalize_public_jwk(header_jwk(ec.generate_private_key(ec.SECP256R1())))


ECDH_M = _ec_jwk()


@pytest.fixture
def aws(monkeypatch):
    fake = FakeAws()
    monkeypatch.setattr(fleets, "get", lambda region: fake)
    return fake


@pytest.fixture
def org():
    return make_org()


def _ask(org, **extra):
    body = {"name": "dimagi", "workspace": "connect", "role_arn": ROLE, "group_name": GROUP,
            "ecdh_public_jwk": ECDH, "min_members": 1, "max_members": 3, "member_turns": 2, **extra}
    return _pat_client(org["pat"]).post(FLEETS, data=body, content_type="application/json")


def _approved(org, **extra) -> RunnerFleet:
    res = _ask(org, **extra)
    assert res.status_code == 201, res.content
    assert org["browser"].post(f"/api/harness/runner-invitations/{res.json()['id']}/approve").status_code == 200
    return RunnerFleet.objects.get(name="dimagi")


def _join(sts, instance):
    cache.clear()
    sts.arn = assumed(instance)
    body = {"name": f"dimagi-{instance.removeprefix('i-')}", "kind": "cloud", "host": "ubuntu@ip",
            "capabilities": {"sessions": True}, "proof": _proof(PAIR_HTU)}
    res = Client().post(PAIR, data=body, content_type="application/json")
    assert res.status_code in (200, 201), res.content
    return Runner.objects.get(pk=res.json()["runner_id"]).device_keys.get()


def _kid(jwk) -> str:
    return crypto_registry.kid(jwk)


# ---- a fleet asked for with its RSA key -------------------------------------------------

def test_the_one_approval_approves_the_rsa_key_and_every_member_carries_it(org, sts, aws, rsa_keys):
    fleet = _approved(org, rsa_public_jwk=rsa_keys[0])
    assert fleet.rsa_public_jwk == rsa_keys[0] and fleet.rsa_approved_by == org["user"]
    aws.add(I1)
    key = _join(sts, I1)
    assert (key.rsa_kid, key.rsa_store) == (_kid(rsa_keys[0]), "aws-kms")
    assert key.rsa_ready and not key.rsa_waiting and key.rsa_approved_by == org["user"]
    # …and the ECDH key exactly as without one.
    assert key.ecdh_jkt == device_keys.thumbprint(ECDH) and key.ecdh_approved_at is not None
    body = org["browser"].get(f"{FLEETS}{fleet.pk}").json()
    assert body["has_rsa_key"] and not body["rsa_waiting"]
    assert body["rsa_fingerprint"] == fleet_charters.fingerprint(_kid(rsa_keys[0]))


def test_a_fleet_without_an_rsa_key_is_exactly_as_before(org, sts, aws):
    fleet = _approved(org)
    assert fleet.rsa_public_jwk == {} and fleet.rsa_approved_at is None
    aws.add(I1)
    key = _join(sts, I1)
    assert (key.rsa_kid, key.rsa_store, key.rsa_public_jwk, key.rsa_approved_at) == ("", "", {}, None)
    body = org["browser"].get(f"{FLEETS}{fleet.pk}").json()
    assert (body["has_rsa_key"], body["rsa_fingerprint"], body["rsa_waiting"]) == (False, "", False)
    assert fleet_rsa.propagate(fleet, fleet.members.all()) == 0


@pytest.mark.parametrize("bad", [
    {"kty": "RSA", "n": "AQAB", "e": "AQAB"},
    {"kty": "EC", "crv": "P-256", "x": ECDH["x"], "y": ECDH["y"]},
])
def test_an_rsa_key_that_is_not_rsa_4096_is_refused(org, bad):
    res = _ask(org, rsa_public_jwk=bad)
    assert res.status_code == 422 and "rsa_public_jwk" in res.json()["detail"]
    assert not RunnerFleet.objects.exists()


# ---- an RSA key added to an approved fleet ------------------------------------------------

def _add(org, fleet, jwk, workspace=""):
    return _pat_client(org["pat"]).post(f"{FLEETS}{fleet.pk}/rsa-key",
                                        data={"rsa_public_jwk": jwk, "workspace": workspace},
                                        content_type="application/json")


def test_an_added_rsa_key_waits_for_one_approval_then_reaches_every_member(org, sts, aws, rsa_keys):
    fleet = _approved(org)
    aws.add(I1)
    aws.add(I2)
    one = _join(sts, I1)
    res = _add(org, fleet, rsa_keys[0])
    assert res.status_code == 200, res.content
    assert res.json()["rsa_waiting"] is True
    one.refresh_from_db()
    # The member goes on with its approved ECDH key; its RSA key waits, as "adding an RSA key".
    assert one.ecdh_ready and one.rsa_kid == _kid(rsa_keys[0]) and one.rsa_waiting and not one.rsa_ready
    two = _join(sts, I2)
    assert two.rsa_waiting
    # Re-sending the same key changes nothing.
    assert _add(org, fleet, rsa_keys[0]).json()["rsa_waiting"] is True
    # No token approves it, nor a stale browser.
    assert _pat_client(org["pat"]).post(f"{FLEETS}{fleet.pk}/rsa-key/approve").status_code == 403
    stale = Client()
    stale.force_login(org["user"])
    assert stale.post(f"{FLEETS}{fleet.pk}/rsa-key/approve").status_code == 403
    res = org["browser"].post(f"{FLEETS}{fleet.pk}/rsa-key/approve")
    assert res.status_code == 200, res.content
    assert res.json()["rsa_waiting"] is False
    for k in (one, two):
        k.refresh_from_db()
        assert k.rsa_ready and k.rsa_approved_by == org["user"] and k.rsa_store == "aws-kms"
    # Twice is a no-op.
    assert org["browser"].post(f"{FLEETS}{fleet.pk}/rsa-key/approve").status_code == 200


def test_only_the_fleets_owner_records_or_approves_its_rsa_key(org, rsa_keys):
    from django.contrib.auth import get_user_model

    from apps.tokens.models import PersonalToken

    fleet = _approved(org)
    other = get_user_model().objects.create_user(username="zed", email="zed@example.org")
    WorkspaceMembership.objects.create(workspace=org["ws"], user=other, role=WorkspaceMembership.ADMIN)
    raw, _ = PersonalToken.create_for_user(user=other, label="workbench")
    assert _pat_client(raw).post(f"{FLEETS}{fleet.pk}/rsa-key", data={"rsa_public_jwk": rsa_keys[0]},
                                 content_type="application/json").status_code == 404
    assert _add(org, fleet, rsa_keys[0]).status_code == 200
    browser = Client()
    browser.force_login(other)
    grant_step_up(browser)
    assert browser.post(f"{FLEETS}{fleet.pk}/rsa-key/approve").status_code == 404
    fleet.refresh_from_db()
    assert fleet.rsa_approved_at is None


def test_approving_with_no_rsa_key_is_refused(org):
    fleet = _approved(org)
    assert org["browser"].post(f"{FLEETS}{fleet.pk}/rsa-key/approve").status_code == 409


def test_a_new_rsa_key_replaces_the_old_and_drops_the_copies_to_it(org, sts, aws, rsa_keys):
    from apps.agents.models import VaultKeyWrap

    fleet = _approved(org, rsa_public_jwk=rsa_keys[0])
    aws.add(I1)
    key = _join(sts, I1)
    vault = fleet.credential_set.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    VaultKeyWrap.objects.create(vault=vault, kv=1, kind=VaultKeyWrap.DEVICE, device_key=key,
                                wrap={"alg": "rsa-oaep-4096", "kid": _kid(rsa_keys[0]), "wk": "x"})
    assert _add(org, fleet, rsa_keys[1]).status_code == 200
    key.refresh_from_db()
    assert key.rsa_kid == _kid(rsa_keys[1]) and key.rsa_waiting
    # The wrap named the old kid: it is gone; an ECDH one would have stayed.
    assert not VaultKeyWrap.objects.filter(device_key=key).exists()


# ---- trees ---------------------------------------------------------------------------------

@pytest.fixture
def tree_world(org, aws):
    jj = org["user"]
    m = Workspace.objects.create(slug="marshellis", display_name="Marshellis", created_by=jj)
    WorkspaceMembership.objects.create(workspace=m, user=jj, role=WorkspaceMembership.EDITOR)
    from django.contrib.auth import get_user_model

    mo = get_user_model().objects.create_user(username="mo", email="mo@example.org")
    WorkspaceMembership.objects.create(workspace=m, user=mo, role=WorkspaceMembership.OWNER)
    mo_browser = Client()
    mo_browser.force_login(mo)
    grant_step_up(mo_browser)
    return {"org": org, "m": m, "mo": mo, "mo_browser": mo_browser}


def _ask_tree(org, fleet, **extra):
    return _pat_client(org["pat"]).post(f"{FLEETS}{fleet.pk}/trees",
                                        data={"workspace": "marshellis", "ecdh_public_jwk": ECDH_M, **extra},
                                        content_type="application/json")


def test_a_trees_rsa_key_comes_with_its_approval(tree_world, rsa_keys):
    org = tree_world["org"]
    fleet = _approved(org, rsa_public_jwk=rsa_keys[0])
    res = _ask_tree(org, fleet, rsa_public_jwk=rsa_keys[1])
    assert res.status_code == 201, res.content
    tree = RunnerFleetTree.objects.get(pk=res.json()["id"])
    assert tree.rsa_public_jwk == rsa_keys[1] and tree.rsa_approved_at is None and not fleet_rsa.waiting(tree)
    assert tree_world["mo_browser"].post(f"{FLEETS}trees/{tree.pk}/approve", data={},
                                         content_type="application/json").status_code == 200
    tree.refresh_from_db()
    assert tree.rsa_approved_by == tree_world["mo"]
    # A runner key of the tree carries the tree's RSA key, in the broker.
    runner = Runner.objects.create(name="dimagi-x-marshellis", kind=Runner.CLOUD, owner=tree_world["mo"],
                                   workspace_id="marshellis", fleet=fleet, fleet_tree=tree, instance_id="i-x")
    signing = _ec_jwk()
    key = fleets._runner_key(tree, runner, signing, runner.name, ECDH_M)
    assert (key.rsa_kid, key.rsa_store) == (_kid(rsa_keys[1]), "kms-broker") and key.rsa_ready


def test_a_trees_rsa_key_is_never_the_fleets_or_another_trees(tree_world, rsa_keys):
    org = tree_world["org"]
    fleet = _approved(org, rsa_public_jwk=rsa_keys[0])
    res = _ask_tree(org, fleet, rsa_public_jwk=rsa_keys[0])
    assert res.status_code == 422 and "RSA key" in res.json()["detail"]
    assert _ask_tree(org, fleet, rsa_public_jwk=rsa_keys[1]).status_code == 201
    # …nor, added later, the fleet's own.
    assert _add(org, fleet, rsa_keys[0], workspace="marshellis").status_code == 422


def test_an_rsa_key_added_to_an_approved_tree_waits_for_its_owner(tree_world, rsa_keys):
    org = tree_world["org"]
    fleet = _approved(org)
    tree_id = _ask_tree(org, fleet).json()["id"]
    assert tree_world["mo_browser"].post(f"{FLEETS}trees/{tree_id}/approve", data={},
                                         content_type="application/json").status_code == 200
    # fleet.sh up again, after the stack made the tree's RSA key: through either route.
    res = _ask_tree(org, fleet, rsa_public_jwk=rsa_keys[1])
    assert res.status_code == 201 and res.json()["rsa_waiting"] is True
    # The fleet's owner (an editor of marshellis) cannot approve it; the tree's owner can.
    assert org["browser"].post(f"{FLEETS}trees/{tree_id}/rsa-key/approve").status_code == 403
    res = tree_world["mo_browser"].post(f"{FLEETS}trees/{tree_id}/rsa-key/approve")
    assert res.status_code == 200, res.content
    assert res.json()["rsa_waiting"] is False and res.json()["has_rsa_key"] is True


# ---- what a holder hands its members ---------------------------------------------------------

def test_an_rsa_copy_goes_only_to_a_member_that_can_open_it(org, sts, aws, rsa_keys):
    from apps.agents.models import VaultKeyWrap

    fleet = _approved(org)
    aws.add(I1)
    _join(sts, I1)
    vault = fleet.credential_set.vaults.get()
    type(vault).objects.filter(pk=vault.pk).update(kv=1)
    rsa_copy = {"alg": "rsa-oaep-4096", "kid": _kid(rsa_keys[0]), "wk": "x"}
    RunnerFleet.objects.filter(pk=fleet.pk).update(vault_wraps={str(vault.pk): {"kv": 1, "wrap": rsa_copy}})
    fleet.refresh_from_db()
    # The fleet has no approved RSA key: a new member is not handed it.
    aws.add(I2)
    two = _join(sts, I2)
    assert not VaultKeyWrap.objects.filter(device_key=two).exists()
    assert fleets._opens({"wrap": {"alg": "ecdh-es"}}, "")
    assert not fleets._opens({"wrap": rsa_copy}, _kid(rsa_keys[1]))
    assert fleets._opens({"wrap": rsa_copy}, _kid(rsa_keys[0]))


def test_a_charter_signs_the_same_statement_with_or_without_an_rsa_key(org, rsa_keys):
    plain = _approved(org)
    without = fleet_charters.offer(plain)
    plain.rsa_public_jwk, plain.rsa_approved_at = rsa_keys[0], plain.approved_at
    with_rsa = fleet_charters.offer(plain)
    drop = lambda o: {k: v for k, v in o.items() if k not in ("issued_at", "statement")}  # noqa: E731
    assert drop(without) == drop(with_rsa)
    assert "rsa" not in without["statement"] and without["statement"].startswith("canopy-vault/v1/charter|")
