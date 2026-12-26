"""An agent asks for a change to its OWN vault and someone who manages that vault approves it
(`apps/agents/credentials/credential_changes.py`, kind `agent.credential_change`).

Pinned: the agent's own login files `POST /api/agents/{slug}/credential-requests` (it is still refused
`PUT /credentials`); the values are sealed to the agent's readers on arrival and no plaintext is kept
on the request, its approval or the card; the preview names each key as new, changed or deleted with
a length and fingerprint, and shows a value only when it was filed as non-secret config; only someone
who manages the vault approves, with a passkey made for THAT request, never an agent's login; approving
writes exactly the change (set + delete) and records it in the settings audit; asking again is
idempotent; a request can be withdrawn, declined or expire, and then applies nothing and drops its
ciphertext; a vault whose key rotated since makes it lapse; a value no turn of the agent could be handed
is refused as it is asked; one that follows an earlier request for the same name says so.
"""
from __future__ import annotations

import datetime as dt
import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import credential_changes as cc
from apps.agents.credentials import zk, zk_seal
from apps.agents.models import Agent, AgentAdmin, AgentCredential, AgentCredentialChange
from apps.agents.services import set_agent_credentials
from apps.approvals import kinds, services
from apps.approvals.models import ApprovalRequest
from apps.events.models import SettingChange
from apps.harness import act_as
from apps.passkeys.testing import give_vault_key, grant_step_up
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import approve_approval
from tests.token_helpers import pat_client

pytestmark = pytest.mark.django_db

J = "application/json"
SECRET = "sk-live-0123456789abcdef"
NEW_PIN = "2.65.0"


@built_once
def w():
    class W:
        pass

    w = W()
    ws = a_workspace("dimagi")
    w.owner = a_member(ws, email="jj@dimagi.com", role=M.OWNER)  # the agent's owner: manages its vault
    w.admin = a_member(ws, email="ad@dimagi.com", role=M.EDITOR)  # its admin: manages its vault too
    w.editor = a_member(ws, email="ed@dimagi.com", role=M.EDITOR)  # may steer it, not manage its vault
    w.ace_login = a_member(ws, email="ace@dimagi-ai.com", role=M.EDITOR)
    w.hal_login = a_member(ws, email="hal@dimagi-ai.com", role=M.OWNER)  # an agent, even as an owner
    w.ace = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=w.owner, user=w.ace_login)
    w.hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=w.owner, user=w.hal_login)
    AgentAdmin.objects.create(agent=w.ace, user=w.admin)
    w.key = give_vault_key(w.owner)  # someone to seal to
    set_agent_credentials(w.ace, {"ACE_CONNECT_APK_VERSION": "2.64.0", "OLD_TOKEN": "gone-soon"}, user=w.owner)
    return w


def _ask(c, slug="ace", values=None, delete=None, show=None, reason="CommCare moved to a newer pinned APK"):
    body = {"values": values if values is not None else {"ACE_CONNECT_APK_VERSION": NEW_PIN, "NEW_KEY": SECRET},
            "delete": delete if delete is not None else ["OLD_TOKEN"], "reason": reason}
    if show is not None:
        body["show"] = show
    return c.post(f"/api/agents/{slug}/credential-requests", data=json.dumps(body), content_type=J)


def _requested(w, **kw):
    r = _ask(pat_client(w.ace_login), **kw)
    assert r.status_code == 201, r.content
    return r.json()


def _open(w, name):
    """The stored value of `name`, opened with the owner's vault key."""
    cred = AgentCredential.objects.get(agent=w.ace, name=name)
    return zk_seal.open_for(cred.value_zk, agent_id=str(w.ace.pk), name=name, kv=cred.kv, kind="member",
                            target=str(w.owner.pk),
                            derive=lambda epk: w.key.exchange(ec.ECDH(), zk.public_key(epk)))


def _decide(user, approval_id, decision):
    c = Client()
    c.force_login(user)
    grant_step_up(c)
    return c.post(f"/api/approvals/{approval_id}/decide", {"decision": decision}, content_type=J)


def test_kind_is_registered_and_needs_a_passkey():
    kind = kinds.get("agent.credential_change")
    assert kind.step_up and not kind.personal
    assert "agent.credential_change" in {k["key"] for k in kinds.catalog()}


def test_the_agent_still_cannot_write_its_vault_directly(w):
    r = pat_client(w.ace_login).put("/api/agents/ace/credentials", data=json.dumps({"values": {"X": "y"}}),
                                    content_type=J)
    assert r.status_code == 403


def test_request_is_masked_and_keeps_no_plaintext(w):
    card = _requested(w)
    assert card["status"] == "pending" and card["approval_url"].endswith(f"/approvals/{card['approval_id']}")
    by_name = {c["name"]: c for c in card["changes"]}
    assert by_name["ACE_CONNECT_APK_VERSION"]["change"] == "changed"
    assert by_name["NEW_KEY"]["change"] == "new"
    assert by_name["OLD_TOKEN"]["change"] == "deleted"
    assert by_name["NEW_KEY"]["value"] is None and by_name["NEW_KEY"]["length"] == len(SECRET)
    fp = by_name["NEW_KEY"]["fingerprint"]
    assert fp == cc.fingerprint(w.ace, "NEW_KEY", SECRET) and len(fp) == 12

    approval = ApprovalRequest.objects.get(pk=card["approval_id"])
    assert approval.kind == "agent.credential_change" and approval.requested_by_agent == w.ace
    assert approval.reason == "CommCare moved to a newer pinned APK"
    plan = "\n".join(approval.plan)
    assert "NEW_KEY: new" in plan and "ACE_CONNECT_APK_VERSION: changed" in plan and "OLD_TOKEN: deleted" in plan
    assert fp in plan

    # No plaintext anywhere on the request, its approval or the card any viewer gets.
    row = AgentCredentialChange.objects.get(pk=card["id"])
    c = Client()
    c.force_login(w.editor)
    seen = c.get(f"/api/approvals/{approval.pk}")
    assert seen.status_code == 200
    for blob in (json.dumps(row.changes), json.dumps(row.sealed), json.dumps(approval.params),
                 approval.title, approval.summary, plan, seen.content.decode(), json.dumps(card)):
        assert SECRET not in blob and NEW_PIN not in blob
    # The values are sealed to the agent's readers at its key version.
    assert set(row.sealed) == {"ACE_CONNECT_APK_VERSION", "NEW_KEY"}
    assert all(v.startswith("zks1:") for v in row.sealed.values()) and row.kv == w.ace.zk_kv


def test_a_value_filed_as_config_is_shown(w):
    card = _requested(w, values={"ACE_CONNECT_APK_VERSION": NEW_PIN}, delete=[], show=["ACE_CONNECT_APK_VERSION"])
    assert card["changes"][0]["value"] == NEW_PIN
    approval = ApprovalRequest.objects.get(pk=card["approval_id"])
    assert any(f'set to "{NEW_PIN}"' in line for line in approval.plan)
    # `show` names only values this request sets.
    r = _ask(pat_client(w.ace_login), values={"A": "b"}, delete=[], show=["C"])
    assert r.status_code == 422


def test_only_a_vault_manager_approves_with_a_passkey_for_this_request(w):
    card = _requested(w)
    approval = ApprovalRequest.objects.get(pk=card["approval_id"])
    # The agent asking, another agent's login (a workspace owner) and someone who only steers it: never.
    for user in (w.ace_login, w.hal_login, w.editor):
        assert not services.may_approve(approval, user), user.email
        assert approve_approval(user, approval.pk).status_code == 403, user.email
    # A recent step-up for something else does not approve it.
    refused = _decide(w.owner, approval.pk, "approve")
    assert refused.status_code == 403 and refused.json()["error"] == "passkey_for_this_request"
    assert services.may_approve(approval, w.admin) and services.may_approve(approval, w.owner)
    approvers = {u.email for u in services.approvers_of(approval)}
    assert {"jj@dimagi.com", "ad@dimagi.com"} <= approvers
    assert not approvers & {"ed@dimagi.com", "ace@dimagi-ai.com", "hal@dimagi-ai.com"}
    assert AgentCredentialChange.objects.get(pk=card["id"]).status == "pending"


def test_approving_applies_exactly_the_change_and_audits_it(w):
    card = _requested(w)
    r = approve_approval(w.admin, card["approval_id"])
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    assert r.json()["result"]["set"] == ["ACE_CONNECT_APK_VERSION", "NEW_KEY"]
    assert r.json()["result"]["deleted"] == ["OLD_TOKEN"] and r.json()["result"]["new"] == ["NEW_KEY"]
    assert _open(w, "ACE_CONNECT_APK_VERSION") == NEW_PIN
    assert _open(w, "NEW_KEY") == SECRET
    assert not AgentCredential.objects.filter(agent=w.ace, name="OLD_TOKEN").exists()
    assert AgentCredential.objects.get(agent=w.ace, name="NEW_KEY").updated_by == w.admin
    w.ace.refresh_from_db()
    assert "NEW_KEY" in w.ace.runtime_secrets
    row = AgentCredentialChange.objects.get(pk=card["id"])
    assert row.status == "applied" and row.decided_by == w.admin and row.sealed == {}
    change = SettingChange.objects.filter(path__endswith=f"/approvals/{card['approval_id']}/approve/finish").get()
    assert change.actor == w.admin
    note = next(c for c in change.changes if c["scope"] == "agent-credentials:ace")
    assert note["before"] == {"ACE_CONNECT_APK_VERSION": "set", "NEW_KEY": "unset", "OLD_TOKEN": "set"}
    assert note["after"] == {"ACE_CONNECT_APK_VERSION": "set", "NEW_KEY": "set", "OLD_TOKEN": "unset"}
    assert SECRET not in json.dumps(change.changes) + json.dumps(change.request)
    # Decided once.
    assert approve_approval(w.owner, card["approval_id"]).status_code == 409


def test_asking_again_for_the_same_change_returns_the_pending_one(w):
    first = _requested(w)
    again = _ask(pat_client(w.ace_login))
    assert again.status_code == 200 and again.json()["id"] == first["id"]
    other = _ask(pat_client(w.ace_login), values={"NEW_KEY": "a different value"})
    assert other.status_code == 201 and other.json()["id"] != first["id"]


def test_someone_who_steers_the_agent_may_ask_but_not_approve_their_own(w):
    r = _ask(pat_client(w.editor), values={"NEW_KEY": SECRET}, delete=[])
    assert r.status_code == 201, r.content
    assert r.json()["requested_by"] == "ed@dimagi.com"
    assert approve_approval(w.editor, r.json()["approval_id"]).status_code == 403


def test_withdraw_by_whoever_asked(w):
    card = _requested(w)
    # Someone who neither asked nor manages the vault cannot.
    assert pat_client(w.editor).delete(f"/api/agents/ace/credential-requests/{card['id']}").status_code == 403
    r = pat_client(w.ace_login).delete(f"/api/agents/ace/credential-requests/{card['id']}")
    assert r.status_code == 200 and r.json()["status"] == "cancelled", r.content
    row = AgentCredentialChange.objects.get(pk=card["id"])
    assert row.sealed == {} and ApprovalRequest.objects.get(pk=card["approval_id"]).status == "cancelled"
    assert _open(w, "ACE_CONNECT_APK_VERSION") == "2.64.0"
    assert pat_client(w.ace_login).delete(f"/api/agents/ace/credential-requests/{card['id']}").status_code == 409


def test_decline_applies_nothing(w):
    card = _requested(w)
    r = _decide(w.owner, card["approval_id"], "decline")
    assert r.status_code == 200 and r.json()["status"] == "declined"
    row = AgentCredentialChange.objects.get(pk=card["id"])
    assert row.status == "declined" and row.sealed == {}
    assert AgentCredential.objects.filter(agent=w.ace, name="OLD_TOKEN").exists()
    listed = pat_client(w.ace_login).get("/api/agents/ace/credential-requests").json()
    assert listed[0]["status"] == "declined"


def test_an_unapproved_request_expires(w):
    card = _requested(w)
    ApprovalRequest.objects.filter(pk=card["approval_id"]).update(expires_at=timezone.now() - dt.timedelta(minutes=1))
    assert services.expire_due() == 1
    row = AgentCredentialChange.objects.get(pk=card["id"])
    assert row.status == "expired" and row.sealed == {}


def test_a_rotated_vault_key_lapses_the_request(w):
    card = _requested(w)
    Agent.objects.filter(pk=w.ace.pk).update(zk_kv=w.ace.zk_kv + 1)
    assert services.expire_due() == 1
    assert AgentCredentialChange.objects.get(pk=card["id"]).status == "expired"


def test_a_failed_apply_closes_the_request_and_changes_nothing(w, monkeypatch):
    card = _requested(w)

    def boom(*a, **kw):
        raise cc.ChangeError("simulated", 409)

    monkeypatch.setattr(cc, "apply", boom)
    r = approve_approval(w.owner, card["approval_id"])
    assert r.status_code == 200 and r.json()["status"] == "failed" and "simulated" in r.json()["error"]
    row = AgentCredentialChange.objects.get(pk=card["id"])
    assert row.status == "failed" and row.sealed == {}
    assert AgentCredential.objects.filter(agent=w.ace, name="OLD_TOKEN").exists()


def test_refusals_when_filing(w):
    c = pat_client(w.ace_login)
    assert _ask(c, values={}, delete=[]).status_code == 422
    assert _ask(c, values={"bad name": "x"}, delete=[]).status_code == 422
    assert _ask(c, values={"A": "  "}, delete=[]).status_code == 422
    assert _ask(c, values={"A": "x"}, delete=["A"]).status_code == 422
    missing = _ask(c, values={}, delete=["NEVER_SET"])
    assert missing.status_code == 409 and "NEVER_SET" in missing.content.decode()
    assert AgentCredentialChange.objects.count() == 0


def test_a_value_too_long_to_store_for_its_readers_is_refused_when_filed(w, monkeypatch):
    """APR-93: the sealed form is checked when filing, not only when an approver applies it."""
    monkeypatch.setattr(zk_seal, "MAX_VALUE_ZK_LEN", 1024)
    r = _ask(pat_client(w.ace_login), values={"BIG": "x" * 2000}, delete=[])
    assert r.status_code == 422, r.content
    body = r.content.decode()
    assert "BIG (2000 characters" in body and "Split it into smaller values" in body
    assert "characters fit" in body and "readers" in body
    assert AgentCredentialChange.objects.count() == 0
    assert _ask(pat_client(w.ace_login), values={"SMALL": "x" * 100}, delete=[]).status_code == 201


PEM = "-----BEGIN FAKE KEY-----\nabc\n-----END FAKE KEY-----"


@pytest.mark.parametrize("name,value,status,says", [
    ("signing.pem", SECRET, 422, "signing.pem: a turn gets each value as an environment variable"),
    ("signing.key-1", SECRET, 422, "letters, digits and underscores, such as SIGNING_KEY_1"),
    ("BLOB", "a\0b-hidden", 400, "NUL byte, which cannot be stored: send binary data base64-encoded"),
])
def test_a_value_no_turn_could_be_handed_is_refused_as_it_is_asked(w, name, value, status, says):
    r = _ask(pat_client(w.ace_login), values={name: value, "FINE": "x"}, delete=[])
    assert r.status_code == status, r.content
    body = r.content.decode()
    assert says in body and "FINE" not in body
    assert SECRET not in body and "hidden" not in body
    assert not AgentCredentialChange.objects.exists() and not ApprovalRequest.objects.exists()


def test_what_a_turn_does_not_need_from_its_environment_is_still_filed(w):
    # An entry canopy reads by name, and the removal of a badly named one.
    set_agent_credentials(w.ace, {"old-key.pem": "x"}, user=w.owner)
    _requested(w, values={"gog-token": "{}"}, delete=["old-key.pem"])


@pytest.mark.parametrize("versions,status", [
    (["0.2.900"], 422), (["0.2.900", ""], 201), (["0.2.900", "0.2.1118"], 201), ([], 201)])
def test_line_breaks_are_refused_only_while_every_machine_is_too_old_for_them(w, monkeypatch, versions, status):
    keys = [SimpleNamespace(runner=SimpleNamespace(health={"canopy_version": v})) for v in versions]
    monkeypatch.setattr(cc.zk, "eligible_device_keys", lambda agent, facts=None: keys)
    monkeypatch.setattr(cc.zk_seal, "seal_for_agent", lambda agent, name, value: "zks1:sealed")
    monkeypatch.setattr(cc, "_refuse_too_long_to_store", lambda *a: None)
    r = _ask(pat_client(w.ace_login), values={"SIGNING_KEY": PEM}, delete=[])
    assert r.status_code == status, r.content
    if status == 422:
        assert "0.2.1118 or later" in r.json()["detail"] and "FAKE" not in r.content.decode()


def _card(user, approval_id):
    c = Client()
    c.force_login(user)
    return c.get(f"/api/approvals/{approval_id}").json()


def test_a_request_that_follows_an_approved_one_for_the_same_name_says_so(w):
    first = _requested(w, values={"NEW_KEY": SECRET}, delete=[])
    assert _card(w.owner, first["approval_id"])["replaces"] is None
    assert approve_approval(w.owner, first["approval_id"]).json()["status"] == "done"
    at = dt.datetime(2026, 12, 26, 22, 16, tzinfo=dt.UTC)
    AgentCredentialChange.objects.filter(pk=first["id"]).update(decided_at=at)
    ApprovalRequest.objects.filter(pk=first["approval_id"]).update(decided_at=at)

    second = _requested(w, values={"NEW_KEY": "another value", "OTHER": "x"}, delete=[])
    mine = _card(w.owner, second["approval_id"])
    assert mine["title"] == "Replaces the one approved 26 Dec 22:16 UTC: change ACE's vault: set NEW_KEY, OTHER"
    assert mine["replaces"]["names"] == ["NEW_KEY"] and mine["replaces"]["status"] == "done"
    assert mine["replaces"]["by_you"] and mine["replaces"]["at"].startswith("2026-12-26T22:16")
    assert mine["replaces"]["url"].endswith(f"/approvals/{first['approval_id']}")
    theirs = _card(w.admin, second["approval_id"])["replaces"]
    assert not theirs["by_you"] and theirs["by"]
    # Another name is not a replacement, and neither is one after a request nobody approved.
    other = _requested(w, values={"UNRELATED": "x"}, delete=[])
    _decide(w.owner, other["approval_id"], "decline")
    again = _requested(w, values={"UNRELATED": "y"}, delete=[])
    for card in (other, again):
        got = _card(w.owner, card["approval_id"])
        assert got["replaces"] is None and got["title"] == "Change ACE's vault: set UNRELATED"


def test_a_request_that_follows_one_still_waiting_says_so_and_then_that_it_was_approved(w):
    first = _requested(w, values={"NEW_KEY": SECRET}, delete=[])
    second = _requested(w, values={"NEW_KEY": "another value"}, delete=[])
    card = _card(w.owner, second["approval_id"])
    assert card["title"].startswith("Another request, not the one asked ")
    assert card["replaces"]["status"] == "pending" and not card["replaces"]["by_you"]
    approve_approval(w.owner, first["approval_id"])
    now = _card(w.owner, second["approval_id"])["replaces"]
    assert now["status"] == "done" and now["by_you"]


def test_a_request_that_follows_one_that_failed_when_approved_says_so(w, monkeypatch):
    first = _requested(w, values={"NEW_KEY": SECRET}, delete=[])
    with monkeypatch.context() as m:
        m.setattr(cc, "apply", lambda *a, **kw: (_ for _ in ()).throw(cc.ChangeError("simulated", 409)))
        assert approve_approval(w.owner, first["approval_id"]).json()["status"] == "failed"
    card = _card(w.owner, _requested(w, values={"NEW_KEY": SECRET}, delete=[])["approval_id"])
    assert card["title"].startswith("Replaces the one approved ")
    assert " (it failed): change ACE's vault" in card["title"]
    assert card["replaces"]["status"] == "failed" and card["replaces"]["by_you"]


def test_nobody_to_seal_to_is_refused(w):
    from apps.passkeys.models import UserVaultKeyset

    UserVaultKeyset.objects.all().delete()
    r = _ask(pat_client(w.ace_login))
    assert r.status_code == 409 and "zk_no_recipients" in r.content.decode()
    assert AgentCredentialChange.objects.count() == 0


def test_an_act_as_you_permission_never_reaches_it():
    assert act_as.route_refusal("POST", "/api/agents/ace/credential-requests", "write", is_tool=False)
