"""Test people: a login to test a workspace with, made in one call with no human.

`POST /api/workspaces/{slug}/test-people/` (apps/agents/testpeople.py, apps/workspaces/testpeople.py).
Security-sensitive: each refusal is pinned here — an address off the workspace's verified
canopy-hosted mail domains, an existing account, an admin or owner role, a caller who is neither
a workspace admin nor an agent acting for one, an agent reaching another agent's vault — and so is
what a test person is: marked everywhere, its token only ever in the requesting agent's vault — locked
to the machine that asked until that machine stores it there, `zk1` under the vault key
(`apps/agents/credentials/agent_mints.py`; the store itself is pinned in tests/test_agent_vault_mints.py).
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import os
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMessage
from django.test import Client, override_settings
from django.utils import timezone

from apps.agents import services
from apps.agents import testpeople as atp
from apps.agents.models import AgentCredential
from apps.brain import consent
from apps.events import activity
from apps.mail.models import MailDomain
from apps.passkeys.models import Passkey, UserVaultKeyset
from apps.tokens.models import PersonalToken
from apps.workspaces import testpeople as wtp
from apps.workspaces.models import TestPerson, WorkspaceMembership
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.vault_mint import a_machine

pytestmark = pytest.mark.django_db
J = "application/json"
M = WorkspaceMembership
ZK_DIR = Path(__file__).resolve().parents[1] / "docs" / "vault" / "zk-v1"
HOME = {"apps": {"home": "household"}}


def _ref():
    spec = importlib.util.spec_from_file_location("zk_v1_reference", ZK_DIR / "zk_v1_reference.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ref = _ref()


def _keyset(user):
    Passkey.objects.create(user=user, credential_id=ref.b64u(b"cred-1"), public_key=b"x", prf_enabled=True)
    priv = ec.generate_private_key(ec.SECP256R1())
    scalar = priv.private_numbers().private_value.to_bytes(32, "big")
    seal = ref.seal_user_key(scalar, str(user.pk), ref.b64u(b"cred-1"), os.urandom(32), os.urandom(16),
                             os.urandom(12))
    return UserVaultKeyset.objects.create(user=user, public_jwk=ref.jwk(priv.public_key()), seals=[seal])


def _manifest() -> dict:
    return {
        "key": "home", "name": "Home",
        "roles": {"household": {"description": "the family's helper"}, "parent": {"capability": "content.write"}},
        "collections": {"chore": {"read": "household", "fields": {"title": {"type": "text", "required": True}}}},
        "actions": {"add": {"role": "household", "op": "create", "collection": "chore", "input": ["title"]}},
        "pages": [{"slug": "list", "role": "household",
                   "code": "function View({data}){return <Table rows={data.v} columns={[]}/>}",
                   "sources": [{"alias": "v", "collection": "chore"}]}],
    }


def _bearer(user) -> Client:
    raw, _ = PersonalToken.create_for_user(user=user, label="test")
    return Client(HTTP_AUTHORIZATION=f"Bearer {raw}")


@pytest.fixture
def w(monkeypatch):
    ws = a_workspace("family")
    owner = a_member(ws, email="mom@example.com", role=M.OWNER)
    _keyset(owner)
    login = a_member(ws, email="scout@family.example", role=M.ADMIN)  # an agent a workspace owner made an admin

    class _In:
        slug, name, description, persona = "scout", "Scout", "", ""
        email, avatar_url = "scout@family.example", ""

    agent = services.upsert_agent(_In(), workspace=ws, owner=owner)
    agent.user = login
    agent.save(update_fields=["user"])
    MailDomain.objects.create(workspace=ws, name="family.example", status="verified", receiving=True)
    c = Client()
    c.force_login(owner)
    r = c.post(f"/api/workspace-apps/{ws.slug}/", {"manifest": _manifest()}, content_type=J)
    assert r.status_code == 201, r.content
    # The box the agent runs on: every request below carries its device proof.
    machine = a_machine(agent, owner, monkeypatch)
    agent.refresh_from_db()
    return {"ws": ws, "owner": owner, "login": login, "agent": agent, "machine": machine}


def _make(client, ws="family", **body):
    payload = {"email": "house-test@family.example", "role": "app_member", "scope": HOME,
               "vault_name": "HOUSEHOLD_TEST_PAT", **body}
    return client.post(f"/api/workspaces/{ws}/test-people/", payload, content_type=J)


def _captured_token(monkeypatch):
    """The raw token on its way to the asking machine — the one place it exists on the server."""
    seen = {}
    real = atp.agent_mints.mint

    def spy(agent, *, name, raw, **kw):
        seen[name] = raw
        return real(agent, name=name, raw=raw, **kw)

    monkeypatch.setattr(atp.agent_mints, "mint", spy)
    return seen


def _made(w, client=None, **body):
    """Make one and store its token, as `canopy test-person create` does."""
    client = client or _bearer(w["login"])
    r = _make(client, **body)
    assert r.status_code == 201, r.content
    stored = w["machine"].store(client, r.json()["mint"])
    assert stored.status_code == 200, stored.content
    return r


# ---- the one call ---------------------------------------------------------------------------


def test_an_agent_whose_login_is_a_workspace_admin_makes_an_app_member_test_person_in_one_call(w, monkeypatch):
    seen = _captured_token(monkeypatch)
    r = _made(w)
    body = r.json()
    assert body["role"] == "app_member" and body["scope"] == HOME
    assert (body["agent"], body["vault_name"]) == ("scout", "HOUSEHOLD_TEST_PAT")
    assert "raw" not in body and seen["HOUSEHOLD_TEST_PAT"] not in r.content.decode()
    user = User.objects.get(email="house-test@family.example")
    assert not user.has_usable_password()
    row = M.objects.get(user=user, workspace=w["ws"])  # authz-exempt: the test's own check
    assert (row.role, row.scope) == (M.GUEST, HOME)
    assert wtp.is_test(user)
    cred = AgentCredential.objects.get(agent=w["agent"], name="HOUSEHOLD_TEST_PAT")
    # Under the vault key, written by the machine that asked; canopy-web cannot read it back.
    assert cred.value_zk.startswith("zk1:") and w["machine"].read(cred.value_zk, cred.name) == seen[cred.name]
    assert body["mint"]["value_sealed"].startswith(("zks1:", "zks3:")) and seen[cred.name] not in str(body)
    # The token signs in as the test person, who lands in their one app.
    me = Client(HTTP_AUTHORIZATION=f"Bearer {seen['HOUSEHOLD_TEST_PAT']}").get("/api/me/").json()
    assert me["email"] == "house-test@family.example" and me["landing"] == "/w/family/apps/home/"
    tok = PersonalToken.objects.get(user=user)
    assert abs((tok.expires_at - TestPerson.objects.get(user=user).expires_at).total_seconds()) < 5


def test_a_workspace_admin_person_names_an_agent_they_administer(w):
    c = _bearer(w["owner"])
    assert _make(c).status_code == 422  # no agent named: nowhere to put the token
    r = _made(w, c, agent="scout")
    assert r.json()["agent"] == "scout"


# ---- refusals ---------------------------------------------------------------------------------


@pytest.mark.parametrize("email", ["someone@gmail.com", "house-test@other.example", "not-an-address"])
def test_an_address_off_the_workspaces_verified_domains_is_refused(w, email):
    MailDomain.objects.create(workspace=a_workspace("elsewhere"), name="other.example", status="verified")
    assert _make(_bearer(w["login"]), email=email).status_code == 422
    assert not User.objects.filter(email=email).exists()


def test_an_unverified_domain_is_refused(w):
    MailDomain.objects.filter(name="family.example").update(status="pending")
    assert _make(_bearer(w["login"])).status_code == 422


@pytest.mark.parametrize(("email", "extra_domain"), [("mom@example.com", "example.com"),
                                                     ("Scout@Family.Example", "")])
def test_an_existing_account_is_never_adopted(w, email, extra_domain):
    if extra_domain:
        MailDomain.objects.create(workspace=w["ws"], name=extra_domain, status="verified")
    before = M.objects.count()
    assert _make(_bearer(w["login"]), email=email).status_code == 409
    assert M.objects.count() == before and not TestPerson.objects.exists()


@pytest.mark.parametrize("role", ["admin", "owner", "superuser"])
def test_an_admin_or_owner_test_person_is_refused(w, role):
    assert _make(_bearer(w["login"]), role=role, scope={}).status_code == 403
    assert not User.objects.filter(email="house-test@family.example").exists()


def test_a_caller_who_is_not_an_admin_nor_an_agent_acting_for_one_is_refused(w):
    editor = a_member(w["ws"], email="kid@example.com", role=M.EDITOR)
    assert _make(_bearer(editor), agent="scout").status_code == 403
    # An agent is not raised to its owner's standing: its own login must be an admin here.
    M.objects.filter(user=w["login"], workspace=w["ws"]).update(role=M.EDITOR)  # authz-exempt: test setup
    assert _make(_bearer(w["login"])).status_code == 403
    # Outside the workspace it is not even there.
    stranger = User.objects.create_user("stranger", "stranger@example.com", "pw")
    assert _make(_bearer(stranger), agent="scout").status_code == 404
    assert not TestPerson.objects.exists()


def test_a_token_that_may_not_mint_is_refused(w):
    from django.test import RequestFactory
    from ninja.errors import HttpError

    from apps.agents import api_test_people
    from apps.harness import act_as
    from apps.tokens import kinds

    assert act_as.route_refusal("POST", "/api/workspaces/family/test-people/", "write", is_tool=True) is not None
    for kind in (kinds.OAUTH, kinds.ACT_AS, kinds.CALLER_TOKEN):
        req = RequestFactory().post("/api/workspaces/family/test-people/")
        req.user, req.auth_credential = w["login"], {"type": kind, "id": 1}
        body = api_test_people.TestPersonIn(email="house-test@family.example", role="app_member", scope=HOME,
                            vault_name="HOUSEHOLD_TEST_PAT")
        with pytest.raises(HttpError) as exc:
            api_test_people.create_test_person(req, "family", body)
        assert exc.value.status_code == 403
    assert not TestPerson.objects.exists()


def test_an_ancestors_domain_is_not_this_workspaces(w):
    from apps.workspaces.models import Workspace

    child = a_workspace("family-kids")
    Workspace.objects.filter(slug="family-kids").update(parent=w["ws"])
    a_member(child, email="scout@family.example", role=M.ADMIN)
    assert _make(_bearer(w["login"]), ws="family-kids").status_code == 422


def test_an_address_someone_was_invited_at_or_proved_is_refused(w):
    from allauth.account.models import EmailAddress

    from apps.workspaces import invites

    invites.create_invite(workspace=a_workspace("elsewhere"), email="alice@family.example", role=M.OWNER,
                          invited_by=w["owner"])
    assert _make(_bearer(w["login"]), email="alice@family.example").status_code == 409
    bob = User.objects.create_user("bobx", "bob-old@example.com", "pw")
    EmailAddress.objects.create(user=bob, email="bob@family.example", verified=True)
    assert _make(_bearer(w["login"]), email="bob@family.example").status_code == 409
    assert not TestPerson.objects.exists()


def test_an_agents_mailbox_address_is_refused(w):
    class _In:
        slug, name, description, persona = "bob", "Bob", "", ""
        email, avatar_url = "bob@family.example", ""

    services.upsert_agent(_In(), workspace=w["ws"], owner=w["owner"])
    assert _make(_bearer(w["login"]), email="bob@family.example").status_code == 409


def test_renew_refuses_a_token_that_may_not_mint(w, tp):
    from django.test import RequestFactory
    from ninja.errors import HttpError

    from apps.agents import api_test_people
    from apps.tokens import kinds

    req = RequestFactory().post("/")
    req.user, req.auth_credential = w["login"], {"type": kinds.OAUTH, "id": 1}
    with pytest.raises(HttpError) as exc:
        api_test_people.renew_test_person(req, "family", tp.user_id, api_test_people.TestPersonRenewIn(expires_in_days=90))
    assert exc.value.status_code == 403


def test_an_agent_seals_only_into_its_own_vault(w):
    assert _make(_bearer(w["login"]), agent="someone-else").status_code == 403


def test_a_vault_value_is_never_replaced(w):
    AgentCredential.objects.create(agent=w["agent"], name="HOUSEHOLD_TEST_PAT", value_zk="zks1:x", kv=0)
    assert _make(_bearer(w["login"])).status_code == 409
    assert not TestPerson.objects.exists()


def test_a_scope_the_app_does_not_vouch_for_is_refused(w):
    assert _make(_bearer(w["login"]), scope={"apps": {"home": "maintainer"}}).status_code == 422


# ---- what a test person is ------------------------------------------------------------------


@pytest.fixture
def tp(w):
    _made(w)
    return TestPerson.objects.get()


def test_a_test_person_joins_nothing_else(w, tp):
    from apps.workspaces import access_requests, invites, login_gate

    other = a_workspace("elsewhere")
    inv = invites.create_invite(workspace=other, email="house-test@family.example", role=M.OWNER,
                                invited_by=w["owner"])
    c = _bearer(tp.user)
    assert c.get("/api/workspaces/invites/mine").json() == []
    assert c.post(f"/api/workspaces/invites/{inv.token}/accept").status_code == 403
    assert not M.objects.filter(user=tp.user, workspace=other).exists()  # authz-exempt: the test's own check
    assert not login_gate.can_create_workspace(tp.user)
    other.access_request_domains = ["family.example"]
    other.auto_approve_role = M.EDITOR
    other.save()
    with pytest.raises(access_requests.AccessRequestError):
        access_requests.request_access(tp.user, "elsewhere")


def test_delete_leaves_a_value_written_since(w, tp):
    AgentCredential.objects.filter(agent=w["agent"], name="HOUSEHOLD_TEST_PAT").update(value_zk="zks1:someone-elses")
    assert _bearer(w["login"]).delete(f"/api/workspaces/family/test-people/{tp.user_id}").status_code == 204
    assert AgentCredential.objects.filter(agent=w["agent"], name="HOUSEHOLD_TEST_PAT").exists()


def test_labelled_test_on_the_members_list(w, tp):
    rows = _bearer(w["owner"]).get("/api/workspaces/family/members/").json()
    mine = {r["email"]: r["is_test"] for r in rows}
    assert mine["house-test@family.example"] is True and mine["mom@example.com"] is False


@override_settings(EMAIL_BACKEND="apps.common.email.SesEmailBackend")
def test_never_sent_a_notification(tp, monkeypatch):
    from apps.common import email as kit

    sent = []
    monkeypatch.setattr(kit.SesEmailBackend, "_ses", lambda self: type("C", (), {
        "send_email": lambda _s, **kw: sent.append(kw["Destination"]["ToAddresses"])})())
    EmailMessage("hi", "x", "canopy@example.com", ["house-test@family.example"]).send()
    EmailMessage("hi", "x", "canopy@example.com", ["Test <house-test@family.example>", "mom@example.com"]).send()
    assert sent == [["mom@example.com"]]
    assert mail.outbox == []


def test_out_of_analytics_coaching_and_learning(w, tp):
    assert activity.emit(activity.CHAT_MESSAGE, workspace=w["ws"], actor=tp.user) is None
    with pytest.raises(consent.RefusedError):
        consent.set_consent(tp.user, classes=["individual"])
    assert consent.live(tp.user) is None
    r = _bearer(tp.user).post("/api/people/me/session-reviewers/", {}, content_type=J)
    assert r.status_code in (404, 422), r.content  # never opted in to coaching


def test_delete_removes_membership_revokes_tokens_and_empties_the_vault_entry(w, tp):
    user_id = tp.user_id
    c = _bearer(w["login"])
    assert c.get("/api/workspaces/family/test-people/").json()[0]["user_id"] == user_id
    assert c.delete(f"/api/workspaces/family/test-people/{user_id}").status_code == 204
    assert not M.objects.filter(user_id=user_id).exists()  # authz-exempt: the test's own check
    assert not PersonalToken.objects.filter(user_id=user_id, revoked_at__isnull=True,
                                            user__is_active=True).exists()
    assert not AgentCredential.objects.filter(agent=w["agent"], name="HOUSEHOLD_TEST_PAT").exists()
    assert c.get("/api/workspaces/family/test-people/").json() == []


def test_it_lapses_unless_renewed(w, tp):
    c = _bearer(w["login"])
    r = c.post(f"/api/workspaces/family/test-people/{tp.user_id}/renew", {"expires_in_days": 60}, content_type=J)
    assert r.status_code == 200, r.content
    tok = PersonalToken.objects.get(user_id=tp.user_id)
    assert tok.expires_at > timezone.now() + dt.timedelta(days=59)
    TestPerson.objects.filter(pk=tp.pk).update(expires_at=timezone.now() - dt.timedelta(minutes=1))
    assert atp.sweep_expired() == 1
    assert not User.objects.filter(pk=tp.user_id, is_active=True).exists()
    assert atp.sweep_expired() == 0


# ---- adopting an existing account (an owner's passkey approval) ----------------------------


ADOPTEE = "real-test@family.example"


@pytest.fixture
def adoptee(w):
    return a_member(w["ws"], email=ADOPTEE, role=M.GUEST)


def _ask_adopt(client, ws="family", **body):
    payload = {"email": ADOPTEE, "vault_name": "HOUSEHOLD_TEST_CANOPY_PAT", "reason": "test the invite flow", **body}
    return client.post(f"/api/workspaces/{ws}/test-people/adopt", payload, content_type=J)


def _approve(approval_id, user, *, stepped_up=True):
    from apps.approvals import services as asvc

    return asvc.decide(approval_id, user, "approve", stepped_up=stepped_up)


def test_adopting_files_an_approval_and_changes_nothing_until_an_owner_approves(w, adoptee, monkeypatch):
    seen = _captured_token(monkeypatch)
    r = _ask_adopt(_bearer(w["login"]))
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["approval_url"].endswith(f"/approvals/{body['approval_id']}") and body["status"] == "pending"
    assert not TestPerson.objects.exists() and not seen
    req = _approve(body["approval_id"], w["owner"])
    assert req.status == "done", req.error
    tp = TestPerson.objects.get(user=adoptee)
    assert tp.adopted and tp.agent_slug == "scout"
    # Approving made no token: the agent asks for one from its machine and stores it.
    assert not seen and not AgentCredential.objects.filter(name="HOUSEHOLD_TEST_CANOPY_PAT").exists()
    _token(w, tp)
    cred = AgentCredential.objects.get(agent=w["agent"], name="HOUSEHOLD_TEST_CANOPY_PAT")
    assert cred.value_zk.startswith("zk1:")
    me = Client(HTTP_AUTHORIZATION=f"Bearer {seen['HOUSEHOLD_TEST_CANOPY_PAT']}").get("/api/me/").json()
    assert me["email"] == ADOPTEE


def _token(w, tp, client=None):
    """`canopy test-person token`: ask for the test person's token and store it."""
    client = client or _bearer(w["login"])
    r = client.post(f"/api/workspaces/family/test-people/{tp.user_id}/token")
    assert r.status_code == 201, r.content
    stored = w["machine"].store(client, r.json()["mint"])
    assert stored.status_code == 200, stored.content
    return r


def test_the_approval_needs_a_passkey_and_an_owner_who_administers_the_agent(w, adoptee):
    from apps.approvals import services as asvc

    approval_id = _ask_adopt(_bearer(w["login"])).json()["approval_id"]
    with pytest.raises(asvc.ApprovalError):
        _approve(approval_id, w["owner"], stepped_up=False)
    admin = a_member(w["ws"], email="dad@example.com", role=M.ADMIN)  # an admin, not an owner
    with pytest.raises(asvc.ApprovalError):
        _approve(approval_id, admin)
    for who in (w["login"], adoptee):  # the asking agent's login, and the account itself
        with pytest.raises(asvc.ApprovalError):
            _approve(approval_id, who)
    assert not TestPerson.objects.exists()


@pytest.mark.parametrize("role", [M.ADMIN, M.OWNER])
def test_an_account_holding_more_than_a_test_role_is_never_adopted(w, role):
    a_member(w["ws"], email=ADOPTEE, role=role)
    assert _ask_adopt(_bearer(w["login"])).status_code == 403


def test_an_account_off_the_domain_or_in_another_workspace_is_never_adopted(w):
    a_member(w["ws"], email="someone@elsewhere.example", role=M.GUEST)
    assert _ask_adopt(_bearer(w["login"]), email="someone@elsewhere.example").status_code == 422
    user = a_member(w["ws"], email=ADOPTEE, role=M.GUEST)
    M.objects.create(workspace=a_workspace("elsewhere"), user=user, role=M.VIEWER)
    assert _ask_adopt(_bearer(w["login"])).status_code == 409


def test_staff_an_agents_owner_or_a_test_person_already_is_never_adopted(w, adoptee, tp):
    assert _ask_adopt(_bearer(w["login"]), email="house-test@family.example").status_code == 409
    adoptee.is_staff = True
    adoptee.save()
    assert _ask_adopt(_bearer(w["login"])).status_code == 403


def test_a_non_admin_or_a_token_that_may_not_mint_cannot_ask(w, adoptee):
    viewer = a_member(w["ws"], email="kid@example.com", role=M.VIEWER)
    assert _ask_adopt(_bearer(viewer)).status_code == 403


@pytest.fixture
def adopted(w, adoptee, monkeypatch):
    seen = _captured_token(monkeypatch)
    other_raw, _ = PersonalToken.create_for_user(user=adoptee, label="the account's own")
    req = _approve(_ask_adopt(_bearer(w["login"])).json()["approval_id"], w["owner"])
    assert req.status == "done", req.error
    tp = TestPerson.objects.get(user=adoptee)
    _token(w, tp)
    tp.refresh_from_db()
    return {"tp": tp, "raw": seen["HOUSEHOLD_TEST_CANOPY_PAT"], "own": other_raw}


def test_an_adopted_account_still_takes_invites_and_gets_mail(w, adopted):
    from apps.workspaces import invites

    user = adopted["tp"].user
    other = a_workspace("elsewhere")
    inv = invites.create_invite(workspace=other, email=ADOPTEE, role=M.VIEWER, invited_by=w["owner"])
    assert [i.token for i in invites.pending_invites_for_user(user)] == [inv.token]
    assert wtp.test_addresses([ADOPTEE]) == set()  # its mail is delivered (routed to the agent)
    assert wtp.is_test(user)


def test_releasing_an_adopted_account_keeps_it_and_its_memberships(w, adopted):
    tp = adopted["tp"]
    user = tp.user
    r = _bearer(w["login"]).delete(f"/api/workspaces/family/test-people/{user.pk}")
    assert r.status_code == 204, r.content
    user.refresh_from_db()
    assert user.is_active and not TestPerson.objects.filter(user=user).exists()
    assert M.objects.filter(user=user, workspace=w["ws"]).exists()  # authz-exempt: the test's own check
    assert not AgentCredential.objects.filter(agent=w["agent"], name="HOUSEHOLD_TEST_CANOPY_PAT").exists()
    assert Client(HTTP_AUTHORIZATION=f"Bearer {adopted['raw']}").get("/api/me/").status_code == 401
    # A token the account held before it was adopted is not the test's to revoke.
    assert Client(HTTP_AUTHORIZATION=f"Bearer {adopted['own']}").get("/api/me/").status_code == 200


def test_an_adopted_account_lapses_into_release_and_the_agent_renews_it(w, adopted):
    tp = adopted["tp"]
    r = _bearer(w["login"]).post(f"/api/workspaces/family/test-people/{tp.user_id}/renew",
                                 {"expires_in_days": 60}, content_type=J)
    assert r.status_code == 200 and r.json()["adopted"] is True
    TestPerson.objects.filter(pk=tp.pk).update(expires_at=timezone.now() - dt.timedelta(minutes=1))
    assert atp.sweep_expired() == 1
    tp.user.refresh_from_db()
    assert tp.user.is_active and not TestPerson.objects.exists()


# ---- a test account's browser session uses canopy's own panel ---------------------------------


def _minted_session(raw) -> Client:
    r = Client(HTTP_AUTHORIZATION=f"Bearer {raw}").post("/api/debug/mint-session/", "{}", content_type=J)
    assert r.status_code == 200, r.content
    c = Client()
    c.cookies[r.json()["cookie_name"]] = r.json()["cookie_value"]
    return c


@override_settings(EMBED_SELF_APP_ID="")
def test_a_test_accounts_minted_session_may_ask_for_the_panel_and_nobody_elses(w, adopted, monkeypatch):
    from apps.embedding import embed_api

    monkeypatch.setattr(embed_api, "_self_app", lambda: None)  # the gate is what is tested, not the app
    mine = _minted_session(adopted["raw"])
    assert mine.post("/api/embed/token").status_code == 404  # past the browser-only gate: no app here
    theirs = _minted_session(PersonalToken.create_for_user(user=w["owner"], label="x")[0])
    assert theirs.post("/api/embed/token").status_code == 403
    assert Client(HTTP_AUTHORIZATION=f"Bearer {adopted['raw']}").post("/api/embed/token").status_code == 403


def test_the_generic_approvals_route_never_files_an_adoption(w, adoptee):
    r = _bearer(w["login"]).post("/api/approvals/", {"kind": "workspace.test_account.adopt", "params": {
        "workspace": "family", "user_id": adoptee.pk, "agent": "scout", "vault_name": "X_PAT"}}, content_type=J)
    assert r.status_code == 422 and "its own route" in r.json()["detail"]


# ---- Google ID-token sign-in (/accounts/google/login/token/): adopted test accounts only ----

@pytest.fixture
def google_token(settings, monkeypatch):
    """A Google-signed ID token for canopy's client, as Google's certs would verify it: the
    claims are what `_verify_and_decode` returns, so the flow after it is allauth's real one."""
    from allauth.socialaccount.providers.google import views as gviews

    settings.SOCIALACCOUNT_PROVIDERS = {"google": {"APP": {"client_id": "canopy-client", "secret": "s", "key": ""},
                                                   "SCOPE": ["profile", "email"]}}
    claims = {}
    monkeypatch.setattr(gviews, "_verify_and_decode", lambda app, credential, verify_signature=True: dict(claims))

    def sign_in(email, next_=""):
        claims.clear()
        claims.update({"iss": "https://accounts.google.com", "aud": "canopy-client", "sub": f"g-{email}",
                       "email": email, "email_verified": True, "hd": email.rpartition("@")[2]})
        c = Client()
        c.cookies["g_csrf_token"] = "x"
        r = c.post("/accounts/google/login/token/", {"credential": "id-token", "g_csrf_token": "x", "next": next_})
        return c, r

    return sign_in


@pytest.fixture
def google_linked(adopted):
    """The adopted account has signed in with Google before (a real account, like production's)."""
    from allauth.socialaccount.models import SocialAccount

    SocialAccount.objects.create(user=adopted["tp"].user, provider="google", uid=f"g-{ADOPTEE}",
                                 extra_data={"email": ADOPTEE})
    return adopted


def _signed_in_as(c) -> int | None:
    uid = c.session.get("_auth_user_id")
    return int(uid) if uid else None


def test_an_adopted_test_account_signs_in_with_a_google_id_token(w, google_linked, google_token):
    adopted = google_linked
    c, r = google_token(ADOPTEE, next_="/w/family/apps/home/")
    assert r.status_code == 302, r.content[:400]
    assert r["Location"] == "/w/family/apps/home/"
    assert _signed_in_as(c) == adopted["tp"].user_id


def test_a_next_off_this_site_is_ignored(w, google_linked, google_token):
    adopted = google_linked
    c, r = google_token(ADOPTEE, next_="https://evil.example/")
    assert r.status_code == 302 and "evil.example" not in r["Location"]
    assert _signed_in_as(c) == adopted["tp"].user_id


def test_a_person_never_signs_in_with_a_google_id_token(w, google_token):
    """A runner holding a Google token a person delegated to an agent could mint this token: it
    must never open the person's canopy account."""
    c, r = google_token("mom@example.com")
    assert r.status_code == 403 and b"only for test accounts" in r.content
    assert _signed_in_as(c) is None


def test_a_made_test_person_or_a_released_account_never_signs_in_with_one(w, tp, google_linked, google_token):
    adopted = google_linked
    c, r = google_token(tp.user.email)
    assert r.status_code == 403 and _signed_in_as(c) is None
    wtp.release(adopted["tp"])
    c, r = google_token(ADOPTEE)
    assert r.status_code == 403 and _signed_in_as(c) is None


def test_releasing_an_adopted_account_withdraws_the_google_sign_in_given_for_it(w, adopted):
    from apps.agents.credentials.google_mint import delegated_entry_name
    from apps.agents.models import VaultEntryAccount

    name = delegated_entry_name(ADOPTEE)
    AgentCredential.objects.create(agent=w["agent"], name=name, account=VaultEntryAccount.DELEGATED,
                                   delegated_by=w["owner"], provider="google", value_zk="zks1.x")
    keep = AgentCredential.objects.create(agent=w["agent"], name=delegated_entry_name("mom@example.com"),
                                          account=VaultEntryAccount.DELEGATED, delegated_by=w["owner"], provider="google",
                                          value_zk="zks1.y")
    atp.remove(adopted["tp"])
    assert not AgentCredential.objects.filter(agent=w["agent"], name=name).exists()
    assert AgentCredential.objects.filter(pk=keep.pk).exists()


# ---- the managing agent gives itself the test account's Google sign-in --------------------------


@pytest.fixture
def mintable(monkeypatch, settings):
    """A runner that can finish the sign-in, without a real box: `start_delegated` only picks it."""
    from apps.agents.credentials import google_mint
    from apps.harness.models import Runner

    settings.SOCIALACCOUNT_PROVIDERS = {
        "google": {"APP": {"client_id": "cid.apps.googleusercontent.com", "secret": "GOCSPX-x"}}}
    box = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, status=Runner.ONLINE,
                                last_heartbeat_at=timezone.now(), capabilities={"google_mint": True})
    monkeypatch.setattr(google_mint, "eligible_runners", lambda agent, person=None: [box])
    monkeypatch.setattr(google_mint, "_owed", lambda mint: None)
    return box


def _google(client, user_id, ws="family", **body):
    return client.post(f"/api/workspaces/{ws}/test-people/{user_id}/google", {"services": ["gmail", "drive"], **body},
                       content_type=J)


def test_the_managing_agent_starts_its_test_accounts_own_google_sign_in(w, adopted, mintable):
    from apps.agents.models import AgentGoogleMint

    user = adopted["tp"].user
    r = _google(_bearer(w["login"]), user.pk)
    assert r.status_code == 200, r.content
    mint = AgentGoogleMint.objects.get(pk=r.json()["id"])
    # The account's own credential, delegated by the account, asked for by the agent's login.
    assert (mint.delegated_by, mint.requested_by, mint.expected_account) == (user, w["login"], ADOPTEE)
    assert mint.services == ["gmail", "drive"]
    got = _bearer(w["login"]).get(f"/api/workspaces/family/test-people/{user.pk}/google/{mint.pk}")
    assert got.status_code == 200 and got.json()["delegated"] is True


def test_nobody_else_starts_it(w, adopted, mintable):
    stranger = a_member(w["ws"], email="aunt@example.com", role=M.ADMIN)
    assert _google(_bearer(stranger), adopted["tp"].user_id).status_code == 404  # not the agent, nor its admin
    assert _google(_bearer(adopted["tp"].user), adopted["tp"].user_id).status_code == 404  # nor the account itself


def test_never_for_a_made_test_person(w, tp, mintable):
    assert _google(_bearer(w["login"]), tp.user_id).status_code == 404  # made, not adopted: no Google account


def test_it_is_in_force_only_while_the_account_is_still_the_agents_test_account(w, adopted):
    from apps.agents.credentials import accounts, google_mint
    from apps.agents.models import VaultEntryAccount

    tp = adopted["tp"]
    entry = AgentCredential.objects.create(agent=w["agent"], name=google_mint.delegated_entry_name(ADOPTEE),
                                           account=VaultEntryAccount.DELEGATED, delegated_by=tp.user,
                                           provider="google", value_zk="zks1.x")
    assert not w["agent"].is_admin(tp.user)
    assert google_mint.manages_test_account(w["agent"], tp.user) and accounts.serves(entry, w["agent"])
    tp.expires_at = timezone.now() - dt.timedelta(minutes=1)
    tp.save(update_fields=["expires_at"])
    assert not google_mint.may_delegate(w["agent"], tp.user) and not accounts.serves(entry, w["agent"])


def test_a_test_account_delegates_only_its_own_google_account(w, adopted, mintable):
    from apps.agents.credentials import google_mint

    with pytest.raises(google_mint.MintRefused) as exc:
        google_mint.start_delegated(w["agent"], user=adopted["tp"].user, account="mom@example.com")
    assert exc.value.code == "not_the_test_account"
