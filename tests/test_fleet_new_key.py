"""One approval of a fleet's new key, confirmed by the machines already approved
(`apps/harness/fleet_vouches.py`, `apps/approvals/kinds/fleet_new_key.py`).

- a machine is asked only about a live approval naming the key it holds, while the fleet's
  RSA key is not on it, and again some hours later; only the fleet's own machines may answer,
  only for its current RSA key, and the latest answer stands;
- the approver gets one personal request, only they see it, and never before a machine answered;
- it is approved only with a passkey and their own signature for every organisation it names;
  a bad signature leaves it waiting; approving adds the key to the approval they already gave;
- signing on the fleet's page closes it; a changed key (the machines' or the person's own), a
  withdrawn approval or a lost admin role ends it; a declined key is never asked about again.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.approvals import services
from apps.approvals.kinds import KindError, fleet_new_key
from apps.approvals.models import ApprovalRequest
from apps.common import crypto_registry
from apps.harness import device_keys, fleet_charters, fleet_vouches
from apps.harness.models import FleetCharter, Runner, RunnerDeviceKey, RunnerFleetTree
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.fleet_charters import (  # noqa: F401 — fixtures
    OTHER_RSA,
    RSA,
    _approve,
    _approve_rsa,
    _give_rsa,
    _sign,
    _signer,
    aws,
    world,
)
from tests.fixtures.runner_fleets import ECDH

pytestmark = [pytest.mark.django_db]

KID, OTHER_KID = crypto_registry.kid(RSA), crypto_registry.kid(OTHER_RSA)
MAC = "m" * 43


@pytest.fixture
def approved(world):  # noqa: F811
    assert _approve(world).status_code == 200
    return {**world, "runner": world["key"].runner}


def _keeper(world, method="get", path="", **kw):  # noqa: F811
    c = world["org"]["browser"]
    return getattr(c, method)(f"/api/harness/runners/{world['runner'].pk}/vault-keeper{path}", **kw)


def _wanted(world):  # noqa: F811
    res = _keeper(world)
    assert res.status_code == 200, res.content
    return res.json()["fleet_vouches"]


def _vouch(world, *, kid=KID, mac=MAC, charter=None):  # noqa: F811
    return _keeper(world, "put", f"/fleet-vouches/{charter or FleetCharter.objects.get(withdrawn_at=None).pk}",
                   data={"rsa_kid": kid, "mac": mac}, content_type="application/json")


def _signature(world, c, kid=KID, priv=None):  # noqa: F811
    msg = fleet_charters.rsa_msg(tree_root=c.tree_root, fleet_id=c.fleet_id, ecdh_jkt=c.ecdh_jkt, rsa_kid=kid, sig=c.sig)
    return {"charter": str(c.pk), "by_jkt": device_keys.thumbprint(world["jwk"]), "sig": _sign(priv or world["priv"], msg)}


def _decide(world, req, sigs, **kw):  # noqa: F811
    return services.decide(req.pk, world["org"]["user"], "approve", stepped_up=True,
                           attachment={"signatures": sigs}, **kw)


def test_a_machine_is_asked_about_the_approval_of_its_own_key(approved):
    assert _wanted(approved) == []  # the fleet has no RSA key
    _give_rsa(approved, approved=False)
    assert _wanted(approved) == []  # nor one its owner approved
    _give_rsa(approved)
    [row] = _wanted(approved)
    c = FleetCharter.objects.get()
    assert (row["id"], row["sig"], row["rsa_kid"], row["by_public_jwk"]) == (str(c.pk), c.sig, KID, approved["jwk"])
    # What the machine checks verifies: the statement rebuilt from the row is the one signed.
    assert fleet_charters.msg(**{k: row[k] for k in ("tree_root", "fleet_id", "ecdh_jkt", "aws_account", "role_arn",
                                                     "owner", "issued_at")}) == fleet_charters.msg_of(c)
    assert _vouch(approved).status_code == 200
    assert _wanted(approved) == []
    # A bad answer is replaced: a machine is asked afresh, and the latest one stands.
    assert len(fleet_vouches.wanted(approved["runner"], timezone.now() + fleet_vouches.ASK_AGAIN)) == 1
    assert _vouch(approved, mac="n" * 43).status_code == 200
    assert FleetCharter.objects.get().rsa_vouch == "n" * 43
    # A replaced key is asked about again.
    _give_rsa(approved, OTHER_RSA)
    assert [r["rsa_kid"] for r in _wanted(approved)] == [OTHER_KID]
    assert _vouch(approved).status_code == 404
    assert _vouch(approved, kid=OTHER_KID).status_code == 200


def test_a_vouch_is_taken_only_from_a_machine_holding_the_approved_key(approved):
    _give_rsa(approved)
    c = FleetCharter.objects.get()
    assert _vouch(approved, mac="short").status_code == 422
    FleetCharter.objects.update(ecdh_jkt="another-fleets")
    assert _wanted(approved) == [] and _vouch(approved, charter=c.pk).status_code == 404
    FleetCharter.objects.update(ecdh_jkt=device_keys.thumbprint(ECDH), withdrawn_at=timezone.now())
    assert _wanted(approved) == [] and _vouch(approved, charter=c.pk).status_code == 404


def test_only_the_fleets_own_machines_with_an_approved_key_are_asked_or_heard(approved):
    """Anyone's runner may register the fleet's PUBLIC key as its own: that proves nothing."""
    _give_rsa(approved)
    runner, c = approved["runner"], FleetCharter.objects.get()
    assert _wanted(approved)
    Runner.objects.filter(pk=runner.pk).update(fleet=None)
    assert _wanted(approved) == [] and _vouch(approved, charter=c.pk).status_code == 404
    Runner.objects.filter(pk=runner.pk).update(fleet=approved["fleet"])
    RunnerDeviceKey.objects.filter(runner=runner).update(ecdh_approved_at=None)
    assert _wanted(approved) == [] and _vouch(approved, charter=c.pk).status_code == 404
    assert FleetCharter.objects.get().rsa_vouch == ""


def test_the_approver_gets_one_personal_request_after_a_machine_answers(approved, client):
    _give_rsa(approved)
    assert fleet_new_key.file_due() == 0
    _vouch(approved)
    assert (fleet_new_key.file_due(), fleet_new_key.file_due()) == (1, 0)
    req = ApprovalRequest.objects.get()
    assert (req.for_user, req.title) == (approved["org"]["user"], "Your cloud machines have a new key")
    card = approved["org"]["browser"].get(f"/api/approvals/{req.pk}").json()
    assert card["can_decide"] and card["step_up"] and card["url"] == f"/approvals/{req.pk}"
    assert card["client_step"] == {"name": "fleet.new_key", "fleet": str(approved["fleet"].pk),
                                   "charters": [str(FleetCharter.objects.get().pk)]}
    other = type(req.for_user).objects.create_user(username="b", email="b@dimagi.com", password="x")
    WorkspaceMembership.objects.create(workspace_id="connect", user=other, role="owner")
    client.force_login(other)
    assert client.get(f"/api/approvals/{req.pk}").status_code == 404
    # Nobody files one by hand.
    assert approved["org"]["browser"].post("/api/approvals/", data={"kind": "fleet.new_key", "params": req.params},
                                           content_type="application/json").status_code == 422


def test_approving_adds_the_key_with_the_persons_own_signature(approved):
    _give_rsa(approved)
    _vouch(approved)
    fleet_new_key.file_due()
    req, c = ApprovalRequest.objects.get(), FleetCharter.objects.get()
    browser = approved["org"]["browser"]
    res = browser.post(f"/api/approvals/{req.pk}/decide", data={"decision": "approve"}, content_type="application/json")
    assert res.status_code == 403  # never without this request's own passkey touch
    good = _signature(approved, c)
    for bad in ([], [{**good, "sig": _signature(approved, c, kid=OTHER_KID)["sig"]}],
                [_signature(approved, c, priv=_signer()[0])], [{**good, "charter": str(approved["fleet"].pk)}]):
        with pytest.raises(services.ApprovalError) as e:
            _decide(approved, req, bad)
        assert e.value.status == 422
    req.refresh_from_db()
    assert req.is_pending and FleetCharter.objects.get().rsa_kid == ""
    assert _decide(approved, req, [good]).status == ApprovalRequest.DONE
    after = FleetCharter.objects.get()
    assert (after.pk, after.sig, after.rsa_kid, after.rsa_sig) == (c.pk, c.sig, KID, good["sig"])
    assert fleet_new_key.file_due() == 0 and _wanted(approved) == []


def test_the_passkey_that_approves_also_steps_up_the_session(approved, monkeypatch):
    """The page then writes the approval into the vaults, through routes that ask for one."""
    from django.test import Client

    from apps.passkeys import services as passkeys
    from apps.passkeys.stepup import SESSION_KEY

    _give_rsa(approved)
    _vouch(approved)
    fleet_new_key.file_due()
    req = ApprovalRequest.objects.get()
    monkeypatch.setattr(passkeys, "finish_assertion", lambda *a, **k: None)
    c = Client()
    c.force_login(approved["org"]["user"])

    def finish(sigs):
        return c.post(f"/api/approvals/{req.pk}/approve/finish", content_type="application/json",
                      data={"credential": {}, "attachment": {"signatures": sigs}})
    assert finish([]).status_code == 422 and SESSION_KEY not in c.session
    assert finish([_signature(approved, FleetCharter.objects.get())]).json()["status"] == "done"
    assert SESSION_KEY in c.session


def test_signing_on_the_fleets_page_closes_the_request(approved):
    _give_rsa(approved)
    _vouch(approved)
    fleet_new_key.file_due()
    assert _approve_rsa(approved).status_code == 200
    assert fleet_new_key.file_due() == 0
    req = ApprovalRequest.objects.get()
    assert (req.status, req.result) == (ApprovalRequest.CANCELLED, {"superseded": True})


@pytest.mark.parametrize("change", ["key", "withdrawn", "vault_key", "role"])
def test_a_request_that_can_no_longer_be_approved_ends(approved, change):
    user = approved["org"]["user"]
    _give_rsa(approved)
    _vouch(approved)
    fleet_new_key.file_due()
    if change == "key":
        _give_rsa(approved, OTHER_RSA)
    elif change == "withdrawn":
        fleet_charters.withdraw(FleetCharter.objects.get(), by=user)
    elif change == "vault_key":
        UserVaultKeyset.objects.filter(user=user).update(public_jwk=_signer()[1])
    else:
        WorkspaceMembership.objects.filter(user=user).update(role="member")
    fleet_new_key.file_due()
    services.expire_due()
    assert ApprovalRequest.objects.get().status == ApprovalRequest.EXPIRED
    if change == "vault_key":  # the fleet's page says what to do instead
        assert fleet_charters.out(FleetCharter.objects.get())["signer_key_current"] is False


def test_a_request_that_ended_unanswered_is_filed_again_and_a_declined_one_is_not(approved):
    _give_rsa(approved)
    _vouch(approved)
    assert fleet_new_key.file_due() == 1
    ApprovalRequest.objects.update(status=ApprovalRequest.EXPIRED)
    assert (fleet_new_key.file_due(), fleet_new_key.file_due()) == (1, 0)
    services.decide(ApprovalRequest.objects.get(status=ApprovalRequest.PENDING).pk, approved["org"]["user"], "decline")
    assert fleet_new_key.file_due() == 0 and ApprovalRequest.objects.count() == 2
    ApprovalRequest.objects.filter(status=ApprovalRequest.DECLINED).update(status=ApprovalRequest.CANCELLED)
    assert fleet_new_key.file_due() == 0  # withdrawing it is an answer too


def _second_tree(world):  # noqa: F811
    """Another organisation the same fleet serves, approved by the same person."""
    fleet, user = world["fleet"], world["org"]["user"]
    ws = Workspace.objects.create(slug="partner", display_name="Partner", created_by=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role="owner")
    _, jwk = _signer()
    tree = RunnerFleetTree.objects.create(fleet=fleet, workspace=ws, requested_by=user, status=RunnerFleetTree.ACTIVE, ecdh_public_jwk=jwk,
                                          rsa_public_jwk=OTHER_RSA, rsa_approved_at=timezone.now())
    o = fleet_charters.offer(tree)
    return fleet_charters.sign(tree, user, issued_at=o["issued_at"], by_jkt=device_keys.thumbprint(world["jwk"]),
                               sig=_sign(world["priv"], o["statement"]))


def test_one_request_covers_every_organisation_i_approved_the_machines_for(approved):
    _give_rsa(approved)
    second = _second_tree(approved)
    _vouch(approved, charter=FleetCharter.objects.get(tree_root="connect").pk)
    assert fleet_new_key.file_due() == 0  # the other organisation's machines have not answered
    FleetCharter.objects.filter(pk=second.pk).update(rsa_vouch_kid=OTHER_KID, rsa_vouch=MAC, rsa_vouched_at=timezone.now())
    assert fleet_new_key.file_due() == 1
    req = ApprovalRequest.objects.get()
    assert "connect and partner" in req.summary
    first = FleetCharter.objects.get(tree_root="connect")
    one, two = _signature(approved, first), _signature(approved, second, kid=OTHER_KID)
    with pytest.raises(services.ApprovalError):
        _decide(approved, req, [one])  # all of them, or nothing
    assert _decide(approved, req, [one, two]).status == ApprovalRequest.DONE
    assert dict(FleetCharter.objects.values_list("tree_root", "rsa_kid")) == {"connect": KID, "partner": OTHER_KID}


def test_a_silent_organisation_holds_the_others_back_for_an_hour_at_most(approved):
    _give_rsa(approved)
    second = _second_tree(approved)
    _vouch(approved, charter=FleetCharter.objects.get(tree_root="connect").pk)
    later = timezone.now() + fleet_vouches.WAIT_FOR_ALL + dt.timedelta(minutes=1)
    assert fleet_new_key.file_due(later) == 1
    FleetCharter.objects.filter(pk=second.pk).update(rsa_vouch_kid=OTHER_KID, rsa_vouch=MAC, rsa_vouched_at=later)
    assert fleet_new_key.file_due(later) == 1  # the late one is asked by itself, the first not twice
    assert sorted(len(r.params["keys"]) for r in ApprovalRequest.objects.all()) == [1, 1]


def test_a_request_names_one_persons_approvals_of_one_fleet(approved):
    with pytest.raises(KindError):
        fleet_new_key._charters(fleet_new_key.Params(keys=[{"charter": approved["fleet"].pk, "rsa_kid": KID}]))
