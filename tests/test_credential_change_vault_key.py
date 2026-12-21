"""Approving an agent's credential change writes each value under the agent's vault key (`zk1`).

Pinned (docs/architecture/vault.md § How a value enters a vault): a request that sets values, for an
agent with a vault key, has a `client_step`; the approval must carry exactly its values encrypted
under the vault key at the request's kv (`attachment`), else it is refused and stays pending;
approving stores exactly those `zk1` values, which open with the vault key; the browser reads the
request's sealed values only through `…/sealed`, which only someone who could approve reaches, and
which carries ciphertext only. A secret request's card writes `zk1` when the person answering holds a
current copy of the vault key, and still takes `zks1` from anyone else who may answer.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import Client

from apps.agents.credentials import secret_requests, zk, zk_seal
from apps.agents.models import Agent, AgentAdmin, AgentCredential, AgentCredentialChange, AgentSecretRequest
from apps.approvals.models import ApprovalRequest
from apps.passkeys.testing import give_vault_key, grant_step_up
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.passkey_confirm import approve_approval
from tests.fixtures.vault_zk import ref
from tests.token_helpers import pat_client

pytestmark = pytest.mark.django_db

J = "application/json"
SECRET = "sk-live-0123456789abcdef"


def _wrap(w, user, priv):
    return SimpleNamespace(kind="member", target=str(user.pk), wrap=ref.wrap_ecdh_es(
        w.vk, priv.public_key(), ref.member_info(str(w.ace.pk), 1, str(user.pk)),
        ec.generate_private_key(ec.SECP256R1()), os.urandom(12)))


@pytest.fixture()
def w():
    w = SimpleNamespace()
    ws = a_workspace("dimagi")
    w.owner = a_member(ws, email="jj@dimagi.com", role=M.OWNER)
    w.admin = a_member(ws, email="ad@dimagi.com", role=M.EDITOR)
    w.editor = a_member(ws, email="ed@dimagi.com", role=M.EDITOR)
    w.ace_login = a_member(ws, email="ace@dimagi-ai.com", role=M.EDITOR)
    w.ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=w.owner, user=w.ace_login,
                                 runtime_secrets=["NEW_KEY"])
    AgentAdmin.objects.create(agent=w.ace, user=w.admin)
    w.owner_key, w.admin_key = give_vault_key(w.owner), give_vault_key(w.admin)
    w.vk = os.urandom(32)
    zk.enable(w.ace, kv=1, values=[], user=w.owner, wraps=[
        _wrap(w, w.owner, w.owner_key), _wrap(w, w.admin, w.admin_key),
        SimpleNamespace(kind="recovery", target=None, wrap=ref.wrap_recovery(
            w.vk, str(w.ace.pk), 1, os.urandom(32), os.urandom(16), os.urandom(12)))])
    w.ace.refresh_from_db()
    return w


def _requested(w, values=None):
    body = {"values": values or {"NEW_KEY": SECRET}, "reason": "the provider rotated it"}
    r = pat_client(w.ace_login).post("/api/agents/ace/credential-requests", data=json.dumps(body), content_type=J)
    assert r.status_code == 201, r.content
    return r.json()


def _browser(user):
    c = Client()
    c.force_login(user)
    return c


def _sealed(user, card):
    return _browser(user).get(f"/api/agents/ace/credential-requests/{card['id']}/sealed")


def _as_approver(w, card, user=None, key=None):
    """What the approval page's browser makes: each sealed value opened with the approver's key and
    encrypted under the vault key."""
    user, key = user or w.owner, key or w.owner_key
    got = _sealed(user, card).json()
    values = []
    for name, sealed in got["values"].items():
        plain = zk_seal.open_for(sealed, agent_id=str(w.ace.pk), name=name, kv=got["kv"], kind="member",
                                 target=str(user.pk), derive=lambda epk: key.exchange(ec.ECDH(), zk.public_key(epk)))
        values.append({"name": name, "value_zk": ref.encrypt_value(w.vk, str(w.ace.pk), name, got["kv"], plain,
                                                                   os.urandom(12))})
    return {"kv": got["kv"], "values": values}


def test_the_card_asks_the_browser_to_write_under_the_vault_key(w):
    card = _requested(w)
    approval = _browser(w.owner).get(f"/api/approvals/{card['approval_id']}").json()
    assert approval["client_step"] == {"name": "vault.credential_change", "agent": "ace", "request": card["id"]}


def test_approving_stores_zk1_under_the_vault_key(w):
    card = _requested(w)
    r = approve_approval(w.admin, card["approval_id"], attachment=_as_approver(w, card, w.admin, w.admin_key))
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    cred = AgentCredential.objects.get(agent=w.ace, name="NEW_KEY")
    assert cred.value_zk.startswith("zk1:") and cred.kv == 1
    assert ref.decrypt_value(w.vk, str(w.ace.pk), "NEW_KEY", 1, cred.value_zk) == SECRET
    row = AgentCredentialChange.objects.get(pk=card["id"])
    assert row.status == "applied" and row.sealed == {}


@pytest.mark.parametrize("bad", [
    None,  # no attachment at all
    "missing",  # a name it sets left out
    "extra",  # a name it does not set
    "kv",  # another key version
    "sealed",  # the sealed value sent back as is
    "garbage",  # not a zk1 value
])
def test_a_sealed_request_is_not_approved_without_its_values_under_the_vault_key(w, bad):
    card = _requested(w, {"NEW_KEY": SECRET, "OTHER": "x-1"})
    good = _as_approver(w, card)
    att = {"kv": good["kv"], "values": list(good["values"])}
    if bad is None:
        att = None
    elif bad == "missing":
        att["values"] = att["values"][:1]
    elif bad == "extra":
        att["values"].append({"name": "STRAY", "value_zk": att["values"][0]["value_zk"]})
    elif bad == "kv":
        att["kv"] = 2
    elif bad == "sealed":
        name = att["values"][0]["name"]
        att["values"][0] = {"name": name, "value_zk": AgentCredentialChange.objects.get(pk=card["id"]).sealed[name]}
    else:
        att["values"][0] = {"name": att["values"][0]["name"], "value_zk": "zk1:!!"}
    r = approve_approval(w.owner, card["approval_id"], attachment=att)
    assert r.status_code == 422, r.content
    assert ApprovalRequest.objects.get(pk=card["approval_id"]).status == "pending"
    assert AgentCredentialChange.objects.get(pk=card["id"]).status == "pending"
    assert not AgentCredential.objects.filter(agent=w.ace, name="NEW_KEY").exists()


def test_a_delete_only_request_takes_no_attachment(w):
    zk.set_values(w.ace, kv=1, user=w.owner, values=[SimpleNamespace(
        name="OLD", value_zk=ref.encrypt_value(w.vk, str(w.ace.pk), "OLD", 1, "v", os.urandom(12)), expect=None)])
    r = pat_client(w.ace_login).post("/api/agents/ace/credential-requests", content_type=J,
                                     data=json.dumps({"delete": ["OLD"], "reason": "unused"}))
    card = r.json()
    assert _browser(w.owner).get(f"/api/approvals/{card['approval_id']}").json()["client_step"] is None
    assert approve_approval(w.owner, card["approval_id"]).json()["status"] == "done"
    assert not AgentCredential.objects.filter(agent=w.ace, name="OLD").exists()


def test_only_an_approver_reads_the_sealed_values_and_only_ciphertext(w):
    card = _requested(w)
    got = _sealed(w.owner, card)
    assert got.status_code == 200
    body = got.json()
    assert body["kv"] == 1 and set(body["values"]) == {"NEW_KEY"}
    assert body["values"]["NEW_KEY"].startswith(("zks1:", "zks3:")) and SECRET not in got.content.decode()
    for user in (w.editor, w.ace_login):
        assert _sealed(user, card).status_code in (403, 404), user.email
    assert pat_client(w.ace_login).get(f"/api/agents/ace/credential-requests/{card['id']}/sealed").status_code == 403
    _browser(w.owner).delete(f"/api/agents/ace/credential-requests/{card['id']}")
    assert _sealed(w.owner, card).status_code == 409


# ---- the fill-in-a-secret card ------------------------------------------------------------


def _secret_request(w):
    return AgentSecretRequest.objects.create(agent=w.ace, name="NEW_KEY", reason="needed",
                                             expires_at=secret_requests.timezone.now() + secret_requests.TTL)


def _fulfil(user, req, value_zk, kv=1):
    c = _browser(user)
    grant_step_up(c)
    return c.put(f"/api/agents/ace/secret-requests/{req.id}/value", content_type=J,
                 data=json.dumps({"kv": kv, "value_zk": value_zk}))


def test_a_key_holder_answers_a_secret_request_under_the_vault_key(w):
    req = _secret_request(w)
    rec = _browser(w.owner).get(f"/api/agents/ace/vault/zk/recipients?secret_request={req.id}").json()
    assert rec["my_wrap"] is not None  # their own copy, which opens the vault key in their browser
    value = ref.encrypt_value(w.vk, str(w.ace.pk), "NEW_KEY", 1, SECRET, os.urandom(12))
    r = _fulfil(w.owner, req, value)
    assert r.status_code == 200, r.content
    cred = AgentCredential.objects.get(agent=w.ace, name="NEW_KEY")
    assert cred.value_zk == value and ref.decrypt_value(w.vk, str(w.ace.pk), "NEW_KEY", 1, cred.value_zk) == SECRET


def test_zk1_from_someone_without_a_current_copy_is_refused(w):
    req = _secret_request(w)
    value = ref.encrypt_value(w.vk, str(w.ace.pk), "NEW_KEY", 1, SECRET, os.urandom(12))
    # An admin of the agent whose copy of the key was never made (no member wrap).
    late = a_member(w.ace.workspace, email="late@dimagi.com", role=M.EDITOR)
    AgentAdmin.objects.create(agent=w.ace, user=late)
    give_vault_key(late)
    rec = _browser(late).get(f"/api/agents/ace/vault/zk/recipients?secret_request={req.id}").json()
    assert rec["my_wrap"] is None
    r = _fulfil(late, req, value)
    assert r.status_code == 422 and "sealed_only" in r.content.decode()
    # The wrong key version, even from a holder.
    assert _fulfil(w.owner, req, value, kv=2).status_code == 422
    assert not AgentCredential.objects.filter(agent=w.ace, name="NEW_KEY").exists()


def test_a_key_holder_may_not_answer_sealed_to_the_readers_of_the_moment(w):
    # Sealed, it would stay unreadable to every machine approved later: the holder writes zk1.
    req = _secret_request(w)
    sealed = zk_seal.seal_for_agent(w.ace, "NEW_KEY", SECRET)
    r = _fulfil(w.owner, req, sealed)
    assert r.status_code == 422 and "vault_key_required" in r.content.decode()
    assert not AgentCredential.objects.filter(agent=w.ace, name="NEW_KEY").exists()
