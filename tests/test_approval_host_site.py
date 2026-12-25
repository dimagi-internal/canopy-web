"""`workspace.host_site.connect`: an agent fills a site in, an owner signs, and it is connected and linked.

Pinned: the authority is the route's (an owner of the workspace, with a passkey touch made for this request); the
preview names the host whose keys canopy would trust; an address that hides its host is refused; a refusal at approval
changes nothing; approving connects the site and links the product in one act.
"""
from __future__ import annotations

from unittest import mock

import pytest
from django.test import Client

from apps.agents.models import Agent
from apps.approvals import cards, kinds, services
from apps.approvals.models import ApprovalRequest
from apps.embedding import jwks
from apps.passkeys.testing import grant_step_up
from apps.products.models import Product
from apps.tokens.models import AppCredential, EmbedAuditLog
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.fixtures.passkey_confirm import approve_approval

pytestmark = pytest.mark.django_db

KIND = "workspace.host_site.connect"
URL = "https://games.example.com/.well-known/jwks.json"


@pytest.fixture(autouse=True)
def public_host():
    with mock.patch.object(jwks, "_refuse_private") as m:
        yield m


@pytest.fixture
def w():
    class W:
        pass

    w = W()
    w.owner, w.admin, w.bot = _user("owner"), _user("admin"), _user("bot")
    w.ws = Workspace.objects.create(slug="games", display_name="Games", created_by=w.owner)
    w.other = Workspace.objects.create(slug="other", display_name="Other", created_by=w.owner)
    for user, role in ((w.owner, WorkspaceMembership.OWNER), (w.admin, WorkspaceMembership.ADMIN),
                       (w.bot, WorkspaceMembership.ADMIN)):
        WorkspaceMembership.objects.create(workspace=w.ws, user=user, role=role)
    w.agent = Agent.objects.create(slug="helper", name="Helper", workspace=w.ws, owner=w.owner, user=w.bot)
    w.product = Product.objects.create(slug="arcade", name="Arcade", workspace=w.ws)
    Product.objects.create(slug="elsewhere", name="Elsewhere", workspace=w.other)
    return w


def params(**over) -> dict:
    return {"workspace": "games", "name": "arcade-site", "jwks_url": URL, "product": "arcade", **over}


def _file(w, **over) -> ApprovalRequest:
    return services.create(kind=KIND, params=params(**over), requested_by_agent=w.agent)[0]


def test_an_agent_files_it_and_the_owner_is_the_one_who_may_sign(w):
    c = Client()
    c.force_login(w.bot)
    r = c.post("/api/approvals/", {"kind": KIND, "params": params()}, content_type="application/json")
    assert r.status_code == 201, r.content
    assert r.json()["step_up"] is True
    k, p = kinds.parse(KIND, params())
    assert [u.pk for u in k.approvers(p, k.describe(p))] == [w.owner.pk]


def test_the_preview_says_whose_keys_are_trusted_and_what_it_allows(w):
    k, p = kinds.parse(KIND, params())
    plan = " ".join(k.describe(p).plan)
    assert f"Signing keys URL: {URL}. canopy trusts what is signed with the keys games.example.com publishes there" in plan
    assert "report for the product Arcade" in plan
    assert "Site URLs: none. It may not show the agent panel" in plan
    assert "who its visitors are" in plan


def test_signing_connects_the_site_and_links_the_product(w):
    req = _file(w)
    r = approve_approval(w.owner, req.pk)
    assert r.status_code == 200 and r.json()["status"] == "done", r.content
    site = AppCredential.objects.get(name="arcade-site", workspace=w.ws)
    assert (site.jwks_url, site.created_by, site.allowed_frame_origins) == (URL, w.owner, [])
    w.product.refresh_from_db()
    assert w.product.site == site
    assert EmbedAuditLog.objects.filter(event=EmbedAuditLog.CONNECT, app=site, actor=w.owner, ok=True).exists()
    c = Client()
    c.force_login(w.owner)
    assert c.get(f"/api/approvals/{req.pk}").json()["status"] == "done"     # still readable once done


def test_a_recent_passkey_touch_does_not_sign_it(w):
    req = _file(w)
    c = Client()
    c.force_login(w.owner)
    grant_step_up(c)
    r = c.post(f"/api/approvals/{req.pk}/decide", {"decision": "approve"}, content_type="application/json")
    assert r.status_code == 403 and r.json()["error"] == "passkey_for_this_request"
    assert not AppCredential.objects.exists()


def test_an_admin_who_is_not_an_owner_cannot_sign(w):
    assert approve_approval(w.admin, _file(w).pk).status_code == 403
    assert not AppCredential.objects.exists()


@pytest.mark.parametrize("over", [
    {"jwks_url": "http://games.example.com/jwks.json"},
    {"jwks_url": "https://games.example.com@evil.example/jwks.json"},
    {"jwks_url": "https://games.example.com/a b"},
    {"jwks_url": "https:///jwks.json"},
    {"jwks_url": "https://[bad/jwks.json"},
    {"name": "arcade site"},
    {"product": "elsewhere"},          # another workspace's reads as not there
    {"product": "nothing"},
    {"host_issuer": "https://games.example.com"},     # more than connecting: by hand only
])
def test_what_cannot_be_filed(w, over):
    with pytest.raises(services.ApprovalError) as exc:
        _file(w, **over)
    assert exc.value.status == 422


@pytest.mark.parametrize("over", [{"agents": ["nobody"]}, {"origins": ["https://*.example.com"]}])
def test_a_refusal_at_signing_changes_nothing(w, over):
    r = approve_approval(w.owner, _file(w, **over).pk)
    assert r.json()["status"] == "failed" and r.json()["error"]
    assert not AppCredential.objects.exists()
    w.product.refresh_from_db()
    assert w.product.site is None


def test_a_private_address_is_refused_at_signing(w, public_host):
    public_host.side_effect = jwks.JwksError("resolves to private address space")
    r = approve_approval(w.owner, _file(w).pk)
    assert r.json()["status"] == "failed" and "private" in r.json()["error"]
    assert not AppCredential.objects.exists()


def test_it_lapses_when_someone_connects_a_site_of_that_name(w):
    req = _file(w)
    AppCredential.create_credential(name="arcade-site", created_by=w.owner, workspace="games")
    closed = services.settle(req.pk)
    assert closed.status == ApprovalRequest.EXPIRED
    assert cards.outcome_line(closed) == (
        "Closed before anyone decided it, because games already has a site named arcade-site.")


def test_the_preview_says_when_another_site_stops_reporting(w):
    w.product.site = AppCredential.create_credential(name="old-site", created_by=w.owner, workspace="games")
    w.product.save()
    k, p = kinds.parse(KIND, params())
    assert any('replaces the site "old-site"' in line for line in k.describe(p).plan)
