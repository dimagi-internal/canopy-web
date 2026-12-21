"""What canopy-web makes for an agent enters its vault `zk1`, written by the agent's own machine.

`apps/agents/credentials/agent_mints.py`: a value made at the agent's request (a test person's
token here; the agent's own login in tests/test_canopy_vault_phase1b.py) is locked to the one
machine that asked, and only that machine, for the login that asked, stores it — once, at the
current kv, add-only unless it replaces, before it expires. Unstored, what it made is undone.
Security-sensitive: each refusal is pinned here.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents import services
from apps.agents.credentials import agent_mints
from apps.agents.models import AgentCredential, AgentVaultMint
from apps.mail.models import MailDomain
from apps.passkeys.testing import give_vault_key
from apps.tokens.models import PersonalToken
from apps.workspaces.models import TestPerson, WorkspaceMembership
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.vault_mint import a_machine

pytestmark = pytest.mark.django_db
J = "application/json"
M = WorkspaceMembership
EMAIL = "viewer-test@family.example"


def _bearer(user) -> Client:
    raw, _ = PersonalToken.create_for_user(user=user, label="test")
    return Client(HTTP_AUTHORIZATION=f"Bearer {raw}")


@pytest.fixture
def w(monkeypatch):
    ws = a_workspace("family")
    owner = a_member(ws, email="mom@example.com", role=M.OWNER)
    give_vault_key(owner)
    login = a_member(ws, email="scout@family.example", role=M.ADMIN)

    class _In:
        slug, name, description, persona = "scout", "Scout", "", ""
        email, avatar_url = "scout@family.example", ""

    agent = services.upsert_agent(_In(), workspace=ws, owner=owner)
    agent.user = login
    agent.save(update_fields=["user"])
    MailDomain.objects.create(workspace=ws, name="family.example", status="verified", receiving=True)
    machine = a_machine(agent, owner, monkeypatch)
    agent.refresh_from_db()
    return {"ws": ws, "owner": owner, "login": login, "agent": agent, "machine": machine, "c": _bearer(login)}


def _ask(w, client=None):
    return (client or w["c"]).post("/api/workspaces/family/test-people/", {
        "email": EMAIL, "role": "viewer", "vault_name": "VIEWER_TEST_PAT"}, content_type=J)


def _mint(w) -> dict:
    r = _ask(w)
    assert r.status_code == 201, r.content
    return r.json()["mint"]


def test_the_value_is_locked_to_the_asking_machine_and_stored_under_the_vault_key(w):
    mint = _mint(w)
    assert (mint["agent"], mint["name"], mint["kv"], mint["replaces"]) == ("scout", "VIEWER_TEST_PAT", 1, False)
    raw = w["machine"].open(mint)
    assert PersonalToken.lookup(raw).user.email == EMAIL
    # Sealed to that machine alone: nobody else, the vault's members included, can open it.
    assert '"kind":"member"' not in mint["value_sealed"]
    assert not AgentCredential.objects.filter(name="VIEWER_TEST_PAT").exists()
    r = w["machine"].store(w["c"], mint)
    assert r.status_code == 200, r.content
    cred = AgentCredential.objects.get(agent=w["agent"], name="VIEWER_TEST_PAT")
    assert cred.value_zk.startswith("zk1:") and cred.kv == 1
    assert w["machine"].read(cred.value_zk, cred.name) == raw
    m = AgentVaultMint.objects.get()
    assert m.stored_at is not None and m.value_sealed == ""
    assert TestPerson.objects.get().vault_value_sha  # so delete takes exactly this value out


def test_without_the_machines_device_proof_nothing_is_made(w):
    """What the MCP tool gets: a pointer to the CLI, and no account, token or record."""
    w["machine"].proving = False
    r = _ask(w)
    assert r.status_code == 409 and r.json()["error"] == "cli_required"
    assert "canopy test-person create" in r.json()["detail"]
    assert not User.objects.filter(email=EMAIL).exists()
    assert not TestPerson.objects.exists() and not AgentVaultMint.objects.exists()


def test_a_browser_session_is_never_handed_a_value(w):
    c = Client()
    c.force_login(w["owner"])
    r = c.post("/api/workspaces/family/test-people/", {
        "email": EMAIL, "role": "viewer", "vault_name": "VIEWER_TEST_PAT", "agent": "scout"}, content_type=J)
    assert r.status_code == 409 and not TestPerson.objects.exists()


def test_a_machine_with_no_copy_of_the_vault_key_is_refused_before_anything_is_made(w):
    from apps.agents.models import AgentVaultWrap

    AgentVaultWrap.objects.all().delete()
    r = _ask(w)
    assert r.status_code == 409 and r.json()["error"] == "zk_wrap_missing"
    assert not TestPerson.objects.exists()


def test_it_is_stored_once(w):
    mint = _mint(w)
    assert w["machine"].store(w["c"], mint).status_code == 200
    again = w["machine"].store(w["c"], mint)
    assert again.status_code == 409 and again.json()["error"] == "mint_closed"


def test_only_the_login_that_asked_from_the_machine_it_was_locked_to_stores_it(w, monkeypatch):
    mint = _mint(w)
    # The owner (an admin of the agent) did not ask for it.
    assert w["machine"].store(_bearer(w["owner"]), mint).status_code == 404
    # The right login, proving another machine of the agent (it could not open the value anyway).
    value_zk = w["machine"].zk1(mint)
    a_machine(w["agent"], w["owner"], monkeypatch, name="other-box")
    r = w["c"].put(f"/api/agents/scout/vault/mints/{mint['id']}", {"kv": 1, "value_zk": value_zk}, content_type=J)
    assert r.status_code == 403 and r.json()["error"] == "foreign_device"
    assert not AgentCredential.objects.filter(name="VIEWER_TEST_PAT").exists()


def test_a_browser_never_stores_one(w):
    mint = _mint(w)
    c = Client()
    c.force_login(w["login"])
    r = c.put(f"/api/agents/scout/vault/mints/{mint['id']}", {"kv": 1, "value_zk": w["machine"].zk1(mint)},
              content_type=J)
    assert r.status_code == 403


def test_it_is_stored_at_the_current_kv_and_only_as_ciphertext(w):
    mint = _mint(w)
    r = w["machine"].store(w["c"], mint, kv=2)
    assert r.status_code == 409 and r.json()["error"] == "zk_kv_mismatch"
    r = w["machine"].store(w["c"], mint, value_zk="the-plain-token")
    assert r.status_code == 422
    assert not AgentCredential.objects.filter(name="VIEWER_TEST_PAT").exists()


def test_it_only_adds(w):
    mint = _mint(w)
    AgentCredential.objects.create(agent=w["agent"], name="VIEWER_TEST_PAT", value_zk="zk1:someone-elses", kv=1)
    r = w["machine"].store(w["c"], mint)
    assert r.status_code == 409 and r.json()["error"] == "already_set"
    assert AgentCredential.objects.get(name="VIEWER_TEST_PAT").value_zk == "zk1:someone-elses"


def test_unstored_in_time_the_test_person_is_removed_and_its_token_revoked(w):
    mint = _mint(w)
    m = AgentVaultMint.objects.get()
    token_id = m.token_id
    assert agent_mints.sweep_expired() == 0
    AgentVaultMint.objects.filter(pk=m.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    r = w["machine"].store(w["c"], mint)
    assert r.status_code == 409 and r.json()["error"] == "mint_expired"
    assert agent_mints.sweep_expired() == 1
    m.refresh_from_db()
    assert m.closed_at is not None and m.value_sealed == ""
    assert not PersonalToken.objects.filter(pk=token_id, revoked_at__isnull=True, user__is_active=True).exists()
    assert not User.objects.filter(email=EMAIL, is_active=True).exists()
    assert agent_mints.sweep_expired() == 0


def test_a_machine_that_cannot_store_it_gives_it_up_at_once(w):
    mint = _mint(w)
    token_id = AgentVaultMint.objects.get().token_id
    assert w["c"].delete(f"/api/agents/scout/vault/mints/{mint['id']}").status_code == 204
    assert not PersonalToken.objects.filter(pk=token_id, revoked_at__isnull=True, user__is_active=True).exists()
    assert not User.objects.filter(email=EMAIL, is_active=True).exists()
    assert w["machine"].store(w["c"], mint).json()["error"] == "mint_closed"


def test_a_test_person_whose_token_was_never_stored_gets_a_new_one(w):
    _mint(w)
    tp = TestPerson.objects.get()
    r = w["c"].post(f"/api/workspaces/family/test-people/{tp.user_id}/token")
    assert r.status_code == 201, r.content
    assert w["machine"].store(w["c"], r.json()["mint"]).status_code == 200
    # Now the vault holds it: no more.
    assert w["c"].post(f"/api/workspaces/family/test-people/{tp.user_id}/token").status_code == 409


def test_deleting_the_test_person_closes_what_waits_for_it(w):
    _mint(w)
    tp = TestPerson.objects.get()
    assert w["c"].delete(f"/api/workspaces/family/test-people/{tp.user_id}").status_code == 204
    assert AgentVaultMint.objects.get().closed_at is not None


def test_an_adopted_accounts_unstored_token_is_revoked_and_the_adoption_kept(w):
    from apps.agents import testpeople

    adoptee = a_member(w["ws"], email="real-test@family.example", role=M.VIEWER)
    tp = testpeople.adopt(workspace=w["ws"], user=adoptee, approver=w["owner"], agent=w["agent"],
                          vault_name="ADOPTED_TEST_PAT")
    assert not AgentCredential.objects.filter(name="ADOPTED_TEST_PAT").exists()  # approving made no token
    r = w["c"].post(f"/api/workspaces/family/test-people/{tp.user_id}/token")
    assert r.status_code == 201, r.content
    m = AgentVaultMint.objects.get()
    AgentVaultMint.objects.filter(pk=m.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert agent_mints.sweep_expired() == 1
    assert PersonalToken.objects.get(pk=m.token_id).revoked_at is not None
    tp.refresh_from_db()
    assert tp.adopted and User.objects.get(pk=adoptee.pk).is_active
    # It asks again and stores this one.
    r = w["c"].post(f"/api/workspaces/family/test-people/{tp.user_id}/token")
    assert w["machine"].store(w["c"], r.json()["mint"]).status_code == 200
    assert AgentCredential.objects.get(name="ADOPTED_TEST_PAT").value_zk.startswith("zk1:")
