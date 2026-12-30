"""Sealed AWS roles: canopy-web carries a role's own AWS key, and the sessions made with it, only
as ciphertext it cannot open (`apps/agents/aws_sealed.py`).

Pinned, with real P-256 keys (the browser's and the machine's halves played here):
* a role's approver key is registered by a superuser in a browser after a step-up, sealed only to
  superusers with a vault key — never to a machine, never as plaintext;
* a standing agent's key is sealed only to the machines that run it, and only for a role it stands for;
* a sealed request needs the role's approver key; only an approver who HOLDS it may approve; approving
  takes the per-request passkey ceremony;
* the approver's browser gets the key sealed to them plus the agent's machines and their
  endorsements, and hands back a session sealed only to those machines, never outlasting the grant;
* the agent's machine gets ciphertext it opens with its own key; canopy-web's custodial route never
  vends a sealed grant; with no sealed source the agent is sent to the custodial route.
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import Client
from django.utils import timezone

from apps.agents import api_aws, aws_sealed
from apps.agents.credentials import vault_members, zk, zk_endorse, zk_seal
from apps.agents.models import Agent, AgentAwsRoleRequest, AwsSealedKey
from apps.agents.schemas.vault import ZkEndorsementIn
from apps.common import crypto_registry as reg
from apps.harness import device_keys
from apps.harness.models import Runner, RunnerDeviceKey, RunnerFleet
from apps.passkeys.models import UserVaultKeyset
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.accounts import stepped_up as _browser
from tests.fixtures.connections_v3 import p1363
from tests.fixtures.crypto_agility import RSA_DEVICE_JWK, I
from tests.fixtures.passkey_confirm import approve_approval
from tests.fixtures.vault_zk import ref
from tests.token_helpers import agent_client, pat_client

pytestmark = pytest.mark.django_db

J = "application/json"
RW_ARN = "arn:aws:iam::858923557655:role/labs-jj-agent-readwrite"
READ_ARN = "arn:aws:iam::858923557655:role/labs-jj-observe-readonly"
KEY = json.dumps({"AccessKeyId": "AKIAEXAMPLEEXAMPLE12", "SecretAccessKey": "not-a-real-secret"})


def _keypair():
    priv = ec.generate_private_key(ec.SECP256R1())
    return priv, ref.jwk(priv.public_key())


def _derive(priv):
    def derive(epk: dict) -> bytes:
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(ref.unb64u(epk["x"]), "big"),
                                            int.from_bytes(ref.unb64u(epk["y"]), "big"),
                                            ec.SECP256R1()).public_key()
        return priv.exchange(ec.ECDH(), pub)
    return derive


@pytest.fixture()
def roles(settings):
    settings.CANOPY_AWS_ROLES = {"labs-read": READ_ARN, "labs-readwrite": RW_ARN}
    settings.CANOPY_AWS_ROLE_AGENTS = {"labs-read": ["hal"], "labs-readwrite": []}
    # The custodial machinery itself, on a write role; the shipped sealed-only fence is pinned in
    # tests/test_aws_role_requests.py.
    settings.CANOPY_AWS_SEALED_ONLY_ROLES = []


@pytest.fixture()
def w(roles, monkeypatch):
    class W:
        pass

    w = W()
    ws = a_workspace("dimagi")
    w.owner = a_member(ws, email="jj@dimagi.com", role=M.OWNER)
    w.owner.is_superuser = True
    w.owner.save()
    w.other_owner = a_member(ws, email="bo@dimagi.com", role=M.OWNER)   # may approve, holds no key
    w.editor = a_member(ws, email="ed@dimagi.com", role=M.EDITOR)
    w.ace_login = a_member(ws, email="ace@dimagi-ai.com", role=M.VIEWER)
    w.hal_login = a_member(ws, email="hal@dimagi-ai.com", role=M.VIEWER)
    w.ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=w.editor, user=w.ace_login)
    w.hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=w.owner, user=w.hal_login)
    # jj's vault key (the approver's half) and one machine that runs each agent (the machine's half).
    w.jj_priv, jj_jwk = _keypair()
    UserVaultKeyset.objects.create(user=w.owner, seals=[], public_jwk=jj_jwk)
    runner = Runner.objects.create(name="box", kind=Runner.CLOUD,
                                   owner=w.owner, workspace=ws)
    w.devices = {}
    for agent in (w.ace, w.hal):
        priv, jwk = _keypair()
        row = RunnerDeviceKey.objects.create(
            runner=runner, kind=RunnerDeviceKey.SOFTWARE, status=RunnerDeviceKey.ACTIVE,
            jkt=f"sig-{agent.slug}", public_jwk={}, ecdh_public_jwk=jwk, ecdh_jkt=device_keys.thumbprint(jwk),
            ecdh_approved_at=timezone.now())
        w.devices[agent.pk] = (row, priv)
    # Which machines run which agent is routing's answer; here, one each.
    monkeypatch.setattr(zk, "eligible_device_keys",
                        lambda agent, facts=None: [w.devices[agent.pk][0]] if agent.pk in w.devices else [])
    return w


def _seal_to_jj(w, role="labs-readwrite"):
    return zk_seal.seal_to(KEY, agent_id=aws_sealed.key_binding(role), name=aws_sealed.KEY_NAME, kv=0,
                           recipients=[("member", str(w.owner.pk), UserVaultKeyset.objects.get(user=w.owner).public_jwk)])


def _seal_to_device(w, agent, plaintext, *, binding, name):
    row, _ = w.devices[agent.pk]
    return zk_seal.seal_to(plaintext, agent_id=binding, name=name, kv=0,
                           recipients=[("device", row.ecdh_jkt, row.ecdh_public_jwk)])


def _register(c, role, value, agent="", akid="AKIAEXAMPLEEXAMPLE12"):
    return c.put(f"/api/aws/sealed-keys/{role}", json.dumps({"access_key_id": akid, "value_zk": value, "agent": agent}),
                 content_type=J)


# --- registering a role's key ---------------------------------------------------------------


def test_a_superuser_registers_the_approvers_key_sealed_to_people_only(w):
    r = _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    assert r.status_code == 200, r.content
    assert r.json()["holders"] == ["jj@dimagi.com"] and r.json()["agent"] == ""
    row = AwsSealedKey.objects.get(role="labs-readwrite", agent=None)
    assert row.value_zk.startswith("zks1:") and "not-a-real-secret" not in row.value_zk
    # jj's own key opens it, and nothing on the server could: it has no private key to try.
    opened = zk_seal.open_for(row.value_zk, agent_id="aws-role:labs-readwrite", name=aws_sealed.KEY_NAME, kv=0,
                              kind="member", target=str(w.owner.pk), derive=_derive(w.jj_priv))
    assert json.loads(opened)["SecretAccessKey"] == "not-a-real-secret"
    listed = {x["role"]: x for x in _browser(w.owner).get("/api/aws/sealed-keys").json()}
    assert listed["labs-readwrite"]["keys"][0]["access_key_id"] == "AKIAEXAMPLEEXAMPLE12"
    assert "value_zk" not in json.dumps(listed)


def test_registering_is_a_superusers_in_a_browser_after_a_step_up_and_never_plaintext(w):
    value = _seal_to_jj(w)
    assert _register(_browser(w.other_owner), "labs-readwrite", value).status_code == 403   # not a superuser
    assert _register(_browser(w.owner, step_up=False), "labs-readwrite", value).status_code == 403
    assert _register(_browser(w.owner), "labs-readwrite", KEY).status_code == 422          # plaintext
    assert _register(_browser(w.owner), "no-such-role", value).status_code == 404
    token = pat_client(w.owner)
    assert _register(token, "labs-readwrite", value).status_code == 403                    # a token: no browser
    assert not AwsSealedKey.objects.exists()


def test_the_approvers_key_is_never_sealed_to_a_machine_or_a_non_superuser(w):
    to_machine = _seal_to_device(w, w.ace, KEY, binding="aws-role:labs-readwrite", name=aws_sealed.KEY_NAME)
    assert _register(_browser(w.owner), "labs-readwrite", to_machine).status_code == 422
    _, bo_jwk = _keypair()
    UserVaultKeyset.objects.create(user=w.other_owner, seals=[], public_jwk=bo_jwk)
    to_bo = zk_seal.seal_to(KEY, agent_id="aws-role:labs-readwrite", name=aws_sealed.KEY_NAME, kv=0,
                            recipients=[("member", str(w.other_owner.pk), bo_jwk)])
    assert _register(_browser(w.owner), "labs-readwrite", to_bo).status_code == 422


def test_a_standing_key_is_sealed_only_to_its_agents_machines_and_only_for_a_role_it_stands_for(w):
    binding = aws_sealed.key_binding("labs-read", w.hal)
    mine = _seal_to_device(w, w.hal, KEY, binding=binding, name=aws_sealed.KEY_NAME)
    theirs = _seal_to_device(w, w.ace, KEY, binding=binding, name=aws_sealed.KEY_NAME)
    assert _register(_browser(w.owner), "labs-read", theirs, agent="hal").status_code == 422
    assert _register(_browser(w.owner), "labs-readwrite", mine, agent="hal").status_code == 422  # not standing
    r = _register(_browser(w.owner), "labs-read", mine, agent="hal")
    assert r.status_code == 200 and r.json()["machines"] == 1


# --- a standing agent's machine ----------------------------------------------------------------


def _sealed_creds(client, slug, role):
    return client.post(f"/api/agents/{slug}/aws-credentials/sealed", json.dumps({"role": role}), content_type=J)


def test_a_standing_agents_machine_gets_its_key_sealed_to_it_and_what_to_ask_sts(w):
    binding = aws_sealed.key_binding("labs-read", w.hal)
    _register(_browser(w.owner), "labs-read", _seal_to_device(w, w.hal, KEY, binding=binding, name=aws_sealed.KEY_NAME),
              agent="hal")
    body = _sealed_creds(agent_client(w.hal), "hal", "labs-read").json()
    assert body["kind"] == "key" and body["binding"] == binding
    assert body["sts"]["role_arn"] == READ_ARN and body["sts"]["source_identity"] == "canopy-agent-hal"
    row, priv = w.devices[w.hal.pk]
    opened = zk_seal.open_for(body["value_zk"], agent_id=binding, name=body["name"], kv=0, kind="device",
                              target=row.ecdh_jkt, derive=_derive(priv))
    assert json.loads(opened)["AccessKeyId"] == "AKIAEXAMPLEEXAMPLE12"
    # No sealed source for another role: the agent is sent to the custodial route.
    none = _sealed_creds(agent_client(w.hal), "hal", "labs-readwrite")
    assert none.status_code == 404 and none.json()["error"] == "no_sealed_source"
    # A browser never gets it.
    assert _sealed_creds(_browser(w.owner), "hal", "labs-read").status_code == 403


# --- a sealed grant -----------------------------------------------------------------------------


def _ask(w, delivery="sealed", minutes=60, **more):
    return agent_client(w.ace).post(
        "/api/agents/ace/aws-role-requests",
        json.dumps({"role": "labs-readwrite", "reason": "resize the labs RDS", "minutes": minutes,
                    "delivery": delivery, **more}), content_type=J)


def test_a_sealed_request_needs_the_roles_key_and_only_a_holder_may_approve_it(w):
    assert _ask(w).status_code == 422                       # no approver key registered yet
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    r = _ask(w)
    assert r.status_code == 201, r.content
    card = r.json()
    assert card["delivery"] == "sealed"
    approval = AgentAwsRoleRequest.objects.get(pk=card["id"]).approval
    assert approve_approval(w.other_owner, approval.pk).status_code == 403     # an owner, but holds no key
    refused = approve_approval(w.other_owner, approval.pk).json()["detail"]
    assert "sealed approver key" in refused and "you hold no copy" in refused and "needs an owner" not in refused
    assert "sealed approver key" in _browser(w.other_owner).get(f"/api/approvals/{approval.pk}").json()["why_not"]
    page = _browser(w.owner).get(f"/api/approvals/{approval.pk}").json()
    assert page["client_step"] == {"name": "aws.sealed_session", "agent": "ace", "request": card["id"]}
    assert any("sealed key" in line for line in page["plan"])


def test_when_no_member_holds_the_key_the_refusal_names_it(w):
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    M.objects.filter(user=w.owner).delete()
    r = _ask(w)
    assert r.status_code == 422 and "sealed approver key" in r.json()["detail"], r.content


def _session(expires: dt.datetime) -> str:
    return json.dumps({"AccessKeyId": "ASIASESSION", "SecretAccessKey": "s", "SessionToken": "t",
                       "Expiration": expires.isoformat()})


def _pending_sealed_grant(w, minutes=60):
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    return AgentAwsRoleRequest.objects.get(pk=_ask(w, minutes=minutes).json()["id"])


def _attachment(w, row, *, agent=None, ends=None):
    ends = ends or timezone.now() + dt.timedelta(minutes=55)
    value = _seal_to_device(w, agent or w.ace, _session(ends), binding=f"aws-grant:{row.pk}",
                            name=aws_sealed.SESSION_NAME)
    return {"value_zk": value, "expires_at": ends.isoformat()}


def _approved_sealed_grant(w, minutes=60):
    """Approved the one way a sealed grant is: the passkey assertion and its sealed session together."""
    row = _pending_sealed_grant(w, minutes)
    r = approve_approval(w.owner, row.approval_id, attachment=_attachment(w, row))
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    row.refresh_from_db()
    return row


def test_a_sealed_grant_is_approved_only_together_with_its_session(w):
    row = _pending_sealed_grant(w)
    # No session, or one sealed to a machine that does not run the agent: refused, still waiting.
    for attachment in (None, _attachment(w, row, agent=w.hal)):
        r = approve_approval(w.owner, row.approval_id, attachment=attachment)
        assert r.status_code == 422, r.content
        row.refresh_from_db()
        assert row.status == "pending" and not row.sealed_session
    r = approve_approval(w.owner, row.approval_id, attachment=_attachment(w, row))
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    row.refresh_from_db()
    assert row.status == "approved" and row.sealed_session.startswith("zks1:")
    assert aws_sealed.session_ok(row)


def _with_rsa(w) -> str:
    """ACE's machine gains the vectors' RSA key, approved; returns its kid."""
    dk = w.devices[w.ace.pk][0]
    dk.rsa_public_jwk, dk.rsa_kid = RSA_DEVICE_JWK, I["rsa_device_kid"]
    dk.rsa_approved_at, dk.rsa_approved_by = timezone.now(), w.owner
    dk.save()
    return dk.rsa_kid


def _vouch(w, kid, *, priv=None) -> dict:
    """What the approver's browser signs for a key they confirmed: an endorsement v3."""
    msg = zk_endorse.endorse_msg_v3(w.ace.pk, "device", kid, reg.RSA_OAEP_4096, kid, reg.ES256).encode()
    ks = UserVaultKeyset.objects.get(user=w.owner)
    return {"kind": "device", "target": kid, "key_jkt": kid, "by_jkt": device_keys.thumbprint(ks.public_jwk),
            "sig": reg.b64u(p1363(priv or w.jj_priv, msg)), "v": 3, "key_alg": reg.RSA_OAEP_4096, "sig_alg": reg.ES256}


def test_confirming_a_machines_key_is_stored_by_the_approvals_own_touch(w):
    kid = _with_rsa(w)
    row = _pending_sealed_grant(w)
    r = approve_approval(w.owner, row.approval_id, attachment={**_attachment(w, row), "endorsements": [_vouch(w, kid)]})
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    assert [(e["target"], e["by"]) for e in zk_endorse.endorsements(w.ace)] == [(kid, str(w.owner.pk))]


def test_an_endorsement_that_does_not_verify_is_dropped_and_the_approval_stands(w):
    kid = _with_rsa(w)
    row = _pending_sealed_grant(w)
    forged = _vouch(w, kid, priv=_keypair()[0])
    r = approve_approval(w.owner, row.approval_id, attachment={**_attachment(w, row), "endorsements": [forged]})
    assert r.json()["status"] == "done", r.content
    assert zk_endorse.endorsements(w.ace) == []


def test_an_approval_vouches_for_nothing_its_approver_could_not_vouch_for_alone(w, monkeypatch):
    """The approval's touch replaces the route's step-up, never its rule about who may vouch."""
    kid = _with_rsa(w)
    item = ZkEndorsementIn(**_vouch(w, kid))
    monkeypatch.setattr(vault_members, "role_of", lambda vault, user: None)
    assert zk_endorse.add_with_approval(w.ace, user=w.owner, items=[item]) == 0
    monkeypatch.setattr(vault_members, "role_of", lambda vault, user: "member")
    monkeypatch.setattr(vault_members, "person_of_device", lambda k: w.editor.pk)
    assert zk_endorse.add_with_approval(w.ace, user=w.owner, items=[item]) == 0


def test_a_fleets_machine_is_named_by_its_fleet(w):
    _with_rsa(w)
    assert "fleet" not in aws_sealed.agent_devices(w.ace)["recipients"][0]
    dk = w.devices[w.ace.pk][0]
    dk.runner.fleet = RunnerFleet(name="dimagi-fleet-1", workspace=w.ace.workspace)
    fleet = aws_sealed.agent_devices(w.ace)["recipients"][0]["fleet"]
    assert (fleet["name"], fleet["workspace"]) == ("dimagi-fleet-1", "dimagi")
    assert fleet["rsa_approved_by"] == "jj@dimagi.com"


def test_a_custodial_grant_takes_nothing_with_its_approval(w):
    gid = _ask(w, delivery="custodial").json()["id"]
    row = AgentAwsRoleRequest.objects.get(pk=gid)
    assert approve_approval(w.owner, row.approval_id, attachment={"value_zk": "x"}).status_code == 422
    assert approve_approval(w.owner, row.approval_id).json()["status"] == "done"


def test_the_approvers_browser_gets_the_key_sealed_to_them_and_the_agents_machines(w):
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    gid = _ask(w).json()["id"]
    sealing = _browser(w.owner).get(f"/api/agents/ace/aws-role-requests/{gid}/sealing")
    assert sealing.status_code == 200, sealing.content
    body = sealing.json()
    assert body["key_binding"] == "aws-role:labs-readwrite" and body["session_binding"] == f"aws-grant:{gid}"
    assert body["sts"]["role_arn"] == RW_ARN and body["sts"]["source_identity"] == "canopy-agent-ace"
    assert [m["target"] for m in body["machines"]["recipients"]] == [w.devices[w.ace.pk][0].ecdh_jkt]
    assert body["machines"]["agent_id"] == str(w.ace.pk)
    # Someone who holds no key, or a token, gets nothing.
    assert _browser(w.other_owner).get(f"/api/agents/ace/aws-role-requests/{gid}/sealing").status_code == 404
    assert pat_client(w.owner).get(f"/api/agents/ace/aws-role-requests/{gid}/sealing").status_code == 403


def _hand_over(c, w, row, value, expires):
    return c.put(f"/api/agents/ace/aws-role-requests/{row.pk}/sealed-session",
                 json.dumps({"value_zk": value, "expires_at": expires.isoformat()}), content_type=J)


def test_the_machine_opens_the_session_and_the_approver_renews_it_sealed_to_its_machines_only(w, monkeypatch):
    custodial = []
    monkeypatch.setattr(api_aws, "sts_client", lambda: custodial.append(1))
    row = _approved_sealed_grant(w)
    binding = aws_sealed.session_binding(row)
    body = _sealed_creds(agent_client(w.ace), "ace", "labs-readwrite").json()
    assert body["kind"] == "session" and body["grant"] == row.pk
    dev, priv = w.devices[w.ace.pk]
    opened = zk_seal.open_for(body["value_zk"], agent_id=binding, name=aws_sealed.SESSION_NAME, kv=0,
                              kind="device", target=dev.ecdh_jkt, derive=_derive(priv))
    assert json.loads(opened)["AccessKeyId"] == "ASIASESSION"
    # Renewing (Make new keys): only the approver, sealed only to the agent's machines, never past the grant.
    ends = timezone.now() + dt.timedelta(minutes=50)
    wrong = _seal_to_device(w, w.hal, _session(ends), binding=binding, name=aws_sealed.SESSION_NAME)
    assert _hand_over(_browser(w.owner), w, row, wrong, ends).status_code == 422
    good = _seal_to_device(w, w.ace, _session(ends), binding=binding, name=aws_sealed.SESSION_NAME)
    assert _hand_over(_browser(w.owner), w, row, good, row.expires_at + dt.timedelta(hours=2)).status_code == 422
    assert _hand_over(_browser(w.other_owner), w, row, good, ends).status_code == 404
    assert _hand_over(_browser(w.owner), w, row, good, ends).status_code == 200
    # canopy-web's own role never vends a sealed grant.
    refused = agent_client(w.ace).post("/api/agents/ace/aws-credentials", json.dumps({"role": "labs-readwrite"}),
                                           content_type=J)
    assert refused.status_code == 403 and refused.json()["error"] == "approval_required"
    assert custodial == []


def test_keys_longer_than_the_approver_read_are_not_stored(w):
    row = _approved_sealed_grant(w)
    AgentAwsRoleRequest.objects.filter(pk=row.pk).update(expires_at=timezone.now() + dt.timedelta(hours=8))
    ends = timezone.now() + dt.timedelta(minutes=115)
    value = _seal_to_device(w, w.ace, _session(ends), binding=aws_sealed.session_binding(row),
                            name=aws_sealed.SESSION_NAME)
    assert _hand_over(_browser(w.owner), w, row, value, ends).status_code == 422
    AgentAwsRoleRequest.objects.filter(pk=row.pk).update(long_running=True)
    assert _hand_over(_browser(w.owner), w, row, value, ends).status_code == 200


def test_an_expired_session_waits_for_the_approver_to_renew_it(w):
    row = _approved_sealed_grant(w)
    AgentAwsRoleRequest.objects.filter(pk=row.pk).update(sealed_session_expires_at=timezone.now())
    pending = _sealed_creds(agent_client(w.ace), "ace", "labs-readwrite")
    assert pending.status_code == 409 and pending.json()["error"] == "session_pending"
    said = pending.json()["detail"]
    assert "ran out at" in said and "Make new keys" in said and "long_running" in said
    assert "has not handed over" not in said


def test_a_revoked_sealed_grant_hands_out_nothing(w):
    row = _approved_sealed_grant(w)
    assert _sealed_creds(agent_client(w.ace), "ace", "labs-readwrite").status_code == 200
    assert _browser(w.owner).delete(f"/api/agents/ace/aws-role-requests/{row.pk}").status_code == 200
    assert _sealed_creds(agent_client(w.ace), "ace", "labs-readwrite").status_code == 404


def test_a_custodial_request_is_unchanged(w, monkeypatch):
    r = _ask(w, delivery="custodial")
    assert r.status_code == 201 and r.json()["delivery"] == "custodial"
    page = _browser(w.owner).get(f"/api/approvals/{AgentAwsRoleRequest.objects.get(pk=r.json()['id']).approval_id}")
    assert page.json()["client_step"] is None


def test_a_sealed_session_is_asked_for_an_hour_at_most_whatever_the_grant(w):
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    gid = _ask(w, minutes=480).json()["id"]
    sealing = _browser(w.owner).get(f"/api/agents/ace/aws-role-requests/{gid}/sealing").json()
    assert sealing["sts"]["duration_seconds"] == 3600
    assert aws_sealed.sts_request(w.ace, "labs-readwrite", grant=None, caller="x", seconds=60)["duration_seconds"] == 900


def test_long_running_work_gets_two_hours_of_keys_and_the_approver_reads_so(w):
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    usual = _ask(w, minutes=480).json()
    card = _ask(w, minutes=480, long_running=True).json()
    assert card["id"] != usual["id"] and card["long_running"] is True and usual["long_running"] is False
    browser = _browser(w.owner)
    sts = browser.get(f"/api/agents/ace/aws-role-requests/{card['id']}/sealing").json()["sts"]
    assert sts["duration_seconds"] == 7200
    page = browser.get(f"/api/approvals/{card['approval_id']}").json()
    assert "2 hours instead of the usual hour" in " ".join(page["plan"])
    page = browser.get(f"/api/approvals/{usual['approval_id']}").json()
    assert "lasts at most 1 hour " in " ".join(page["plan"])
    # Never past the grant, and never for keys canopy-web makes itself.
    short = _ask(w, minutes=90, long_running=True).json()
    assert short["id"] == card["id"]                       # the same ask, still waiting
    AgentAwsRoleRequest.objects.filter(pk=card["id"]).update(minutes=90)
    sts = browser.get(f"/api/agents/ace/aws-role-requests/{card['id']}/sealing").json()["sts"]
    assert sts["duration_seconds"] == 5400
    assert _ask(w, delivery="custodial", long_running=True).status_code == 422


# --- registering under an act-as-you permission ---------------------------------------------------


def _act_as_token(w, scope):
    """An act-as-you token for jj, approved with his passkey (`harness.act_as`), in a running turn."""
    import uuid

    from apps.harness import act_as
    from apps.harness.models import ActAsGrant, Turn

    turn = Turn.objects.create(agent=w.hal, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="seal the keys",
                               idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_via="chat",
                               initiator_assurance="session", initiator_user=w.owner, status=Turn.RUNNING)
    now = timezone.now()
    grant = ActAsGrant.objects.create(person=w.owner, agent=w.hal, turn=turn, login_token_id=1, reason="seal",
                                      requested_scope=scope, scope=scope, status=ActAsGrant.APPROVED,
                                      request_expires_at=now + dt.timedelta(minutes=30), approved_at=now,
                                      decided_at=now, expires_at=now + dt.timedelta(minutes=30))
    return act_as.collect_token(grant)


def test_a_superuser_registers_a_key_through_their_act_as_write_permission_but_never_read_or_a_pat(w):
    value = _seal_to_jj(w)
    for scope in ("read",):
        token = _act_as_token(w, scope)
        r = Client().put("/api/aws/sealed-keys/labs-readwrite", json.dumps(
            {"access_key_id": "AKIAEXAMPLEEXAMPLE12", "value_zk": value, "agent": ""}),
            content_type=J, HTTP_AUTHORIZATION=f"Bearer {token}")
        assert r.status_code == 403, r.content
    assert _register(pat_client(w.owner), "labs-readwrite", value).status_code == 403
    assert not AwsSealedKey.objects.exists()
    token = _act_as_token(w, "write")
    r = Client().put("/api/aws/sealed-keys/labs-readwrite", json.dumps(
        {"access_key_id": "AKIAEXAMPLEEXAMPLE12", "value_zk": value, "agent": ""}),
        content_type=J, HTTP_AUTHORIZATION=f"Bearer {token}")
    assert r.status_code == 200, r.content
    assert AwsSealedKey.objects.get(role="labs-readwrite", agent=None).value_zk == value


# --- vouches, for the box's AWS broker ----------------------------------------------------------


def _broker():
    import importlib.util
    import pathlib
    import sys

    path = pathlib.Path(__file__).resolve().parent.parent / "runner" / "ec2" / "aws_broker.py"
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("aws_broker_for_vouches", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_the_agents_machine_reads_the_vouches_the_box_broker_accepts(w, monkeypatch):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    from apps.agents.credentials import zk_endorse
    from apps.agents.models import AgentVaultEndorsement

    monkeypatch.setattr(zk, "member_ids", lambda agent, facts=None: {w.owner.pk})
    row, _ = w.devices[w.hal.pk]
    jj_jwk = UserVaultKeyset.objects.get(user=w.owner).public_jwk
    r, s = decode_dss_signature(w.jj_priv.sign(
        zk_endorse.endorse_msg(w.hal.pk, "device", row.ecdh_jkt, row.ecdh_jkt).encode(), ec.ECDSA(hashes.SHA256())))
    AgentVaultEndorsement.objects.create(
        agent=w.hal, kind="device", target=row.ecdh_jkt, key_jkt=row.ecdh_jkt, endorser=w.owner,
        endorser_jkt=device_keys.thumbprint(jj_jwk), sig=ref.b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big")))

    res = agent_client(w.hal).get("/api/agents/hal/aws-credentials/vouches")
    assert res.status_code == 200, res.content
    body = res.json()
    assert body["agent_id"] == str(w.hal.pk) and [v["key_jkt"] for v in body["vouches"]] == [row.ecdh_jkt]

    broker = _broker()
    monkeypatch.setattr(broker, "VOUCHERS", {device_keys.thumbprint(jj_jwk): jj_jwk})
    monkeypatch.setattr(broker, "AGENT_IDS", {"hal": str(w.hal.pk)})
    assert broker.thumbprint(row.ecdh_public_jwk) == row.ecdh_jkt
    assert broker.vouched("hal", row.ecdh_jkt, body["vouches"])
    other, _ = w.devices[w.ace.pk]
    assert not broker.vouched("hal", other.ecdh_jkt, body["vouches"])

    # Another agent's login reads nobody's vouches but its own.
    assert agent_client(w.ace).get("/api/agents/hal/aws-credentials/vouches").status_code in (403, 404)


# --- keys limited to the actions the request named (tests/test_aws_limited_keys.py has the rest) ------------


def test_the_approvers_browser_is_told_to_limit_the_keys_first_and_renewed(w):
    instance = "arn:aws:ec2:us-east-1:858923557655:instance/i-0abc1234def567890"
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    r = _ask(w, actions=[{"action": "ssm:SendCommand", "on": instance}])
    row = AgentAwsRoleRequest.objects.get(pk=r.json()["id"])
    url = f"/api/agents/ace/aws-role-requests/{row.pk}/sealing"
    # A page from before this would drop the policy and make keys for the whole role: it gets no role key.
    old = _browser(w.owner).get(url)
    assert old.status_code == 409 and old.json()["error"] == "page_out_of_date" and "key_value_zk" not in old.json()
    first = _browser(w.owner).get(url + "?sends_policy=true").json()
    assert json.loads(first["sts"]["policy"])["Statement"] == [
        {"Effect": "Allow", "Action": ["ssm:SendCommand"], "Resource": [instance, "arn:aws:ssm:*:*:document/*"]}]
    assert first["limits"] == [f"ssm:SendCommand, only on {instance}, with any command document"]
    assert approve_approval(w.owner, row.approval_id, attachment=_attachment(w, row)).json()["status"] == "done"
    renewed = _browser(w.owner).get(url + "?sends_policy=true").json()
    assert renewed["sts"]["policy"] == first["sts"]["policy"]
    assert _sealed_creds(agent_client(w.ace), "ace", "labs-readwrite").json()["limits"] == first["limits"]


def test_a_sealed_request_that_names_no_action_is_asked_of_sts_as_before(w):
    _register(_browser(w.owner), "labs-readwrite", _seal_to_jj(w))
    gid = _ask(w).json()["id"]
    body = _browser(w.owner).get(f"/api/agents/ace/aws-role-requests/{gid}/sealing").json()
    assert "policy" not in body["sts"] and body["limits"] == []


def test_a_sealed_grant_whose_keys_ran_out_gives_way_to_one_that_has_keys(w):
    whole = _approved_sealed_grant(w, 480)
    r = _ask(w, actions=[{"action": "ecs:UpdateService", "on": "labs-jj-web"}])
    row = AgentAwsRoleRequest.objects.get(pk=r.json()["id"])
    approve_approval(w.owner, row.approval_id, attachment=_attachment(w, row))
    ask = agent_client(w.ace)
    assert _sealed_creds(ask, "ace", "labs-readwrite").json()["grant"] == whole.pk
    AgentAwsRoleRequest.objects.filter(pk=whole.pk).update(sealed_session_expires_at=timezone.now())
    assert _sealed_creds(ask, "ace", "labs-readwrite").json()["grant"] == row.pk
    picked = ask.post("/api/agents/ace/aws-credentials/sealed", json.dumps({"role": "labs-readwrite", "grant": whole.pk}),
                      content_type=J)
    assert picked.status_code == 409 and picked.json()["grant"] == whole.pk
