"""Fleet charters (`apps/harness/fleet_charters.py`): one approval of a fleet for an
organisation's vaults, signed in the browser after comparing the fleet key's fingerprint.

The rules these hold:
- the statement names the organisation, the fleet, its exact ECDH key, its AWS account and
  role, its owner and when; the fingerprint is the browser's and `fleet.sh`'s;
- only an admin of the organisation's root with a vault key signs, behind a passkey, with
  their OWN vault key, over a fresh `issued_at`; a bad signature is refused;
- a keeper trusts only charters inside a vault's own signed record (canopy `vault_record`):
  canopy-web hands it the WITHDRAWN ones, so it stops counting them, and the approving
  browser is told every vault of the organisation to write the charter into;
- withdrawing marks every vault of the organisation the fleet holds a copy of for a keeper
  rotation that leaves the fleet out;
- a chartered fleet machine is the keeper's to let in (`wrap_route`), so the fleet page
  says a keeper is passing it on instead of asking for a person;
- withdrawing, or retiring the fleet, ends it.
"""
# ruff: noqa: F811 — the fixtures are imported
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import vault_members, zk
from apps.agents.models import AgentVaultWrap
from apps.common import crypto_registry
from apps.harness import device_keys, fleet_charters, fleets
from apps.harness.models import FleetCharter
from apps.passkeys.models import UserVaultKeyset
from apps.passkeys.testing import grant_step_up
from tests.fixtures.fleet_charters import (  # noqa: F401 — fixtures
    I1,
    I2,
    OTHER_RSA,
    RSA,
    _approve,
    _approve_rsa,
    _b64u,
    _give_rsa,
    _member,
    _offer,
    _sign,
    _signer,
    aws,
    world,
)
from tests.fixtures.runner_fleets import ECDH, FLEETS

pytestmark = [pytest.mark.django_db]

def test_the_statement_names_the_org_fleet_key_account_role_owner_and_time(world):
    o = _offer(world)
    jkt = device_keys.thumbprint(ECDH)
    fleet = world["fleet"]
    assert o["statement"] == (f"canopy-vault/v1/charter|connect|{fleet.pk}|{jkt}|123456789012|{fleet.role_arn}"
                              f"|{world['org']['user'].email}|scope=tree|{o['issued_at']}")
    assert o["fingerprint"] == fleet_charters.fingerprint(jkt)
    assert len(o["fingerprint"].split(" ")) == 8 and o["fingerprint"].upper() == o["fingerprint"]
    assert o["can_sign"] is True and o["mine"] is None


def test_an_admin_approves_once_with_their_own_vault_key(world):
    res = _approve(world)
    assert res.status_code == 200, res.content
    c = FleetCharter.objects.get()
    assert c.signer == world["org"]["user"] and c.tree_root == "connect"
    assert c.ecdh_jkt == device_keys.thumbprint(ECDH)
    assert res.json()[0]["mine"]["fingerprint"] == fleet_charters.fingerprint(c.ecdh_jkt)
    # Signing again replaces it: one live approval per person.
    assert _approve(world).status_code == 200
    assert FleetCharter.objects.filter(withdrawn_at__isnull=True).count() == 1


def test_a_signature_over_anything_else_is_refused(world):
    assert _approve(world, tamper="x").status_code == 422
    assert not FleetCharter.objects.exists()


def test_an_old_statement_is_refused(world):
    old = (timezone.now() - dt.timedelta(hours=2)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    assert _approve(world, issued_at=old).status_code == 422


def test_approving_needs_a_passkey(world):
    c = Client()
    c.force_login(world["org"]["user"])  # no step-up
    res = _approve(world, client=c)
    assert res.status_code in (401, 403)
    assert not FleetCharter.objects.exists()


def test_someone_who_is_not_an_admin_of_the_org_cannot_see_or_sign(world):
    other = get_user_model().objects.create_user(username="mallory", email="m@example.com")
    c = Client()
    c.force_login(other)
    grant_step_up(c)
    assert c.get(f"{FLEETS}{world['fleet'].pk}/charter").status_code == 404


def test_the_approver_is_told_every_vault_of_the_organisation_and_which_they_can_open(world):
    _approve(world)
    rows = world["org"]["browser"].get(f"{FLEETS}{world['fleet'].pk}/charter/vaults").json()
    [hal] = [r for r in rows if r["slug"] == "hal"]
    assert hal["kind"] == "agent" and hal["held"] is True and hal["role"] in ("owner", "admin")
    # The workspace each vault is in, so the browser reaches it there even from a page of
    # another organisation the fleet serves.
    assert hal["workspace"] == world["hal"].workspace_id


def test_a_withdrawn_charter_is_named_to_keepers_and_its_fleets_vaults_rotate(world):
    _approve(world)
    c = FleetCharter.objects.get()
    assert fleet_charters.withdrawn_sigs("connect") == []
    AgentVaultWrap.objects.create(agent=world["hal"], kv=1, kind=AgentVaultWrap.DEVICE, device_key=world["key"],
                                  wrap={"alg": "ecdh-es", "epk": "x", "n": "y", "ct": "z"})
    fleet_charters.withdraw(c, by=world["org"]["user"], why="withdrawn")
    assert fleet_charters.withdrawn_sigs("connect") == [c.sig]
    assert vault_members.vault_for_agent(world["hal"]).keeper_rotate == [world["key"].ecdh_jkt]
    # Signing again is the same approval: the replaced one is not "withdrawn".
    _approve(world)
    _approve(world)
    assert len(fleet_charters.withdrawn_sigs("connect")) == 1


def test_a_chartered_machine_is_the_keepers_to_let_in(world):
    assert zk.wrap_route(world["hal"], world["key"]) != "keeper"
    _approve(world)
    assert zk.wrap_route(world["hal"], world["key"]) == "keeper"
    rows = {r["slug"]: r for r in world["org"]["browser"].get(f"{FLEETS}{world['fleet'].pk}/agents").json()}
    assert rows["hal"]["status"] == "waiting" and "keeper" in rows["hal"]["detail"]


def test_withdrawing_or_retiring_the_fleet_ends_it(world):
    _approve(world)
    res = world["org"]["browser"].post(f"{FLEETS}{world['fleet'].pk}/charter/withdraw", data={},
                                       content_type="application/json")
    assert res.status_code == 200, res.content
    assert zk.wrap_route(world["hal"], world["key"]) != "keeper"
    _approve(world)
    fleets.retire(world["fleet"])
    assert not FleetCharter.objects.filter(withdrawn_at__isnull=True).exists()


def test_a_new_vault_is_handed_my_own_approvals_for_its_organisation(world):
    _approve(world)
    browser = world["org"]["browser"]
    [c] = browser.get(f"{FLEETS}charters/mine?agent=hal").json()
    assert c["sig"] == FleetCharter.objects.get().sig and c["tree_root"] == "connect"
    assert browser.get(f"{FLEETS}charters/mine?agent=nobody").json() == []
    other = get_user_model().objects.create_user(username="ed", email="ed@example.com")
    c2 = Client()
    c2.force_login(other)
    assert c2.get(f"{FLEETS}charters/mine?agent=hal").json() == []


def test_an_agents_aws_vouches_carry_its_organisations_live_charters(world):
    """A fleet machine's AWS broker accepts the tree's charter over the fleet key, so the
    vouches `canopy aws credentials` hands it carry the signed statement as signed."""
    assert _approve(world).status_code == 200
    c = FleetCharter.objects.get()
    res = world["org"]["browser"].get("/api/agents/hal/aws-credentials/vouches")
    assert res.status_code == 200, res.content
    (out,) = res.json()["charters"]
    assert out["statement"] == fleet_charters.msg_of(c)
    assert out["statement"].startswith("canopy-vault/v1/charter|connect|")
    assert out["by_jkt"] == device_keys.thumbprint(world["jwk"]) and out["sig"] == c.sig

    fleet_charters.withdraw(c, by=world["org"]["user"], why="withdrawn")
    assert world["org"]["browser"].get("/api/agents/hal/aws-credentials/vouches").json()["charters"] == []


def test_the_machines_a_sealed_aws_grant_seals_to_carry_the_trees_charters(world):
    """The approver's browser seals a grant's session only to machines someone it trusts vouched
    for. A fleet machine is vouched for by its tree's charter, never per device, so the machines
    it is handed carry the live charters, the agent's tree, and each signer's vault key while it
    is still the one that signed; without them a grant is sealed past every fleet box."""
    from apps.agents import aws_sealed

    assert _approve(world).status_code == 200
    c = FleetCharter.objects.get()
    out = aws_sealed.agent_devices(world["hal"])
    assert out["tree_root"] == "connect"
    (ch,) = out["charters"]
    assert ch["statement"] == fleet_charters.msg_of(c) and ch["sig"] == c.sig
    assert ch["by"] == str(world["org"]["user"].pk) and ch["by_jkt"] == device_keys.thumbprint(world["jwk"])
    assert ch["by_public_jwk"] == world["jwk"]
    # The charter names a key the grant may be sealed to: one of the agent's machines.
    assert c.ecdh_jkt in {r["target"] for r in out["recipients"]}

    # The signer replaced their vault key: nothing to verify the old signature with, so no key.
    _, other = _signer()
    UserVaultKeyset.objects.filter(user=world["org"]["user"]).update(public_jwk=other)
    assert aws_sealed.agent_devices(world["hal"])["charters"][0]["by_public_jwk"] is None

    fleet_charters.withdraw(c, by=world["org"]["user"], why="withdrawn")
    assert aws_sealed.agent_devices(world["hal"])["charters"] == []


# ---- the second signature: the fleet's RSA key -------------------------------------------

def test_the_rsa_statement_is_the_one_the_browser_and_the_cli_build():
    # The same literal is pinned in canopy's tests/test_vault_zk_v3_writers.py and charter.test.ts.
    assert fleet_charters.rsa_msg(tree_root="dimagi", fleet_id="f1", ecdh_jkt="EC", rsa_kid="RK", sig="S1") == (
        "canopy-vault/v3/charter|dimagi|f1|EC|rsa-oaep-4096|RK|es256|S1")


def test_the_offer_names_the_rsa_key_once_it_is_approved_for_the_machines(world):
    assert _offer(world)["rsa_kid"] == ""
    _give_rsa(world, approved=False)
    assert _offer(world)["rsa_kid"] == ""
    _give_rsa(world)
    o = _offer(world)
    assert (o["rsa_kid"], o["rsa_public_jwk"]) == (crypto_registry.kid(RSA), RSA)
    assert o["rsa_fingerprint"] == fleet_charters.fingerprint(crypto_registry.kid(RSA))


def test_the_rsa_key_joins_my_approval_and_leaves_the_charter_as_it_was(world):
    from apps.agents import aws_sealed

    _give_rsa(world)
    assert _approve(world).status_code == 200
    before = FleetCharter.objects.get()
    res = _approve_rsa(world)
    assert res.status_code == 200, res.content
    c = FleetCharter.objects.get()
    assert (c.pk, c.sig, c.withdrawn_at) == (before.pk, before.sig, None)
    assert res.json()[0]["mine"]["rsa_kid"] == c.rsa_kid == crypto_registry.kid(RSA)
    browser = world["org"]["browser"]
    [mine] = browser.get(f"{FLEETS}charters/mine?agent=hal").json()
    [sealed] = aws_sealed.agent_devices(world["hal"])["charters"]
    for row in (mine, sealed):
        assert (row["sig"], row["rsa_kid"], row["rsa_sig"]) == (c.sig, c.rsa_kid, c.rsa_sig)
    # A key the fleet replaces is approved again, over the same charter.
    _give_rsa(world, OTHER_RSA)
    assert _approve_rsa(world).status_code == 409
    assert _approve_rsa(world, kid=crypto_registry.kid(OTHER_RSA)).status_code == 200


def test_an_rsa_signature_over_anything_else_is_refused(world):
    _give_rsa(world)
    assert _approve_rsa(world).status_code == 409  # nothing approved to add it to
    assert _approve(world).status_code == 200
    assert _approve_rsa(world, sig_of="another-charter").status_code == 422
    assert _approve_rsa(world, kid="not-the-fleets").status_code == 409
    assert _approve_rsa(world, priv=_signer()[0]).status_code == 422
    c = Client()
    c.force_login(world["org"]["user"])  # no step-up
    assert _approve_rsa(world, client=c).status_code == 403
    assert FleetCharter.objects.get().rsa_sig == ""


def test_approving_the_fleet_again_does_not_carry_the_rsa_signature_over(world):
    """It names the first charter's signature, so it would not verify on the new one."""
    _give_rsa(world)
    assert _approve(world).status_code == 200 and _approve_rsa(world).status_code == 200
    assert _approve(world).status_code == 200
    assert FleetCharter.objects.get(withdrawn_at__isnull=True).rsa_kid == ""
