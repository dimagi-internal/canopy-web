"""`workspace.host_site.change`: an agent fills a change to a connected site in, and an owner's yes makes it.

Pinned: the authority is the route's (an owner); it only adds, so a change made while it waits survives; keys, issuer
and webhook cannot be asked for; what cannot work is refused when filed; it stays readable once done.
"""
from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.models import Agent
from apps.approvals import services
from apps.approvals.models import ApprovalRequest
from apps.embedding import embed_apps
from apps.tokens.models import AppCredential, EmbedAuditLog
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user

pytestmark = pytest.mark.django_db

KIND = "workspace.host_site.change"
URL = "https://games.example.com"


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
    Agent.objects.create(slug="maker", name="Maker", workspace=w.ws, owner=w.owner)
    Agent.objects.create(slug="stranger", name="Stranger", workspace=w.other, owner=w.owner)
    w.site = AppCredential.create_credential(name="arcade", created_by=w.owner, workspace="games")
    return w


def params(**over) -> dict:
    return {"workspace": "games", "name": "arcade", "add_origins": [URL], "add_agents": ["maker"],
            "default_agent": "maker", **over}


def _file(w, **over) -> ApprovalRequest:
    return services.create(kind=KIND, params=params(**over), requested_by_agent=w.agent)[0]


def _decide(user, req):
    c = Client()
    c.force_login(user)
    return c.post(f"/api/approvals/{req.pk}/decide", {"decision": "approve"}, content_type="application/json")


def test_an_agent_files_it_and_an_owners_yes_makes_the_change(w):
    c = Client()
    c.force_login(w.bot)
    r = c.post("/api/approvals/", {"kind": KIND, "params": params()}, content_type="application/json")
    assert r.status_code == 201, r.content
    req = ApprovalRequest.objects.get(pk=r.json()["id"])
    assert any(f"Site URLs: {URL} added" in line for line in req.plan)
    assert any("Default agent: maker" in line for line in req.plan)
    done = _decide(w.owner, req)
    assert done.status_code == 200 and done.json()["status"] == "done", done.content
    w.site.refresh_from_db()
    assert w.site.frame_origins() == [URL]
    assert embed_apps.default_agent_slug(w.site) == "maker"
    assert EmbedAuditLog.objects.filter(event=EmbedAuditLog.UPDATE, app=w.site, actor=w.owner, ok=True).exists()
    c.force_login(w.owner)
    assert c.get(f"/api/approvals/{req.pk}").json()["status"] == "done"


@pytest.mark.parametrize("who", ["admin", "bot"])
def test_only_an_owner_may_say_yes(w, who):
    assert _decide(getattr(w, who), _file(w)).status_code == 403
    w.site.refresh_from_db()
    assert not w.site.frame_origins() and not w.site.allowed_agents.exists()


def test_what_changed_while_it_waited_survives(w):
    req = _file(w)
    embed_apps.update(user=w.owner, app=w.site, workspace_slug="games", origins=["https://new.example.com"],
                      agents=["helper"])
    assert _decide(w.owner, req).json()["status"] == "done"
    w.site.refresh_from_db()
    assert w.site.frame_origins() == ["https://new.example.com", URL]
    assert set(w.site.allowed_agents.values_list("agent__slug", flat=True)) == {"helper", "maker"}


@pytest.mark.parametrize("over", [
    {"name": "nothing"},
    {"add_agents": ["stranger"], "default_agent": ""},        # another workspace's
    {"add_agents": [], "default_agent": "helper"},            # not one the site offers
    {"add_origins": ["https://*.example.com"]},
    {"add_origins": ["https://a" + "a" * 260 + ".example.com"]},     # long enough to push the rest out of a Slack card
    {"add_origins": [], "add_agents": [], "default_agent": ""},
    {"jwks_url": "https://evil.example/jwks.json"},
    {"host_issuer": "https://evil.example"},
    {"reply_webhook_url": "https://evil.example"},
])
def test_what_cannot_be_filed(w, over):
    with pytest.raises(services.ApprovalError) as exc:
        _file(w, **over)
    assert exc.value.status == 422


def test_an_agent_gone_by_the_yes_changes_nothing(w):
    req = _file(w)
    Agent.objects.filter(slug="maker").delete()
    assert _decide(w.owner, req).json()["status"] == "failed"
    w.site.refresh_from_db()
    assert not w.site.frame_origins()


def test_it_lapses_when_the_site_is_disconnected(w):
    req = _file(w)
    embed_apps.revoke(w.site)
    assert services.settle(req.pk).status == ApprovalRequest.EXPIRED


def test_an_editor_may_not_file_it_and_learns_nothing(w):
    editor = _user("editor")
    WorkspaceMembership.objects.create(workspace=w.ws, user=editor, role=WorkspaceMembership.EDITOR)
    c = Client()
    c.force_login(editor)
    said = []
    for name in ("arcade", "nothing"):
        r = c.post("/api/approvals/", {"kind": KIND, "params": params(name=name)}, content_type="application/json")
        said.append((r.status_code, r.json()["detail"]))
    assert said[0] == said[1] and said[0][0] == 403


def test_a_yes_never_lands_on_another_site_of_the_same_name(w):
    req = _file(w)
    embed_apps.revoke(w.site)
    again = AppCredential.create_credential(name="arcade", created_by=w.owner, workspace="games")
    assert _decide(w.owner, req).json()["status"] == "failed"
    again.refresh_from_db()
    assert not again.frame_origins() and not again.allowed_agents.exists()


def test_a_default_agent_set_meanwhile_is_kept_and_nothing_else_is_done(w):
    req = _file(w)
    embed_apps.update(user=w.owner, app=w.site, workspace_slug="games", agents=["helper"], default_agent="helper")
    r = _decide(w.owner, req).json()
    assert r["status"] == "failed" and "another Default agent" in r["error"]
    w.site.refresh_from_db()
    assert embed_apps.default_agent_slug(w.site) == "helper"
    assert not w.site.frame_origins()


def test_what_the_site_has_already_is_refused_so_the_plan_says_only_what_is_new(w):
    embed_apps.update(user=w.owner, app=w.site, workspace_slug="games", agents=["maker"])
    with pytest.raises(services.ApprovalError, match="already has maker"):
        _file(w)


def test_a_site_url_cannot_carry_a_newline_into_a_header(w):
    """One stored with it broke every page whose header lists the sites, for every workspace."""
    embed_apps.update(user=w.owner, app=w.site, workspace_slug="games", origins=[URL + "\n/"])
    assert w.site.allowed_frame_origins == [URL]
    w.site.allowed_frame_origins = [URL + "\n"]
    assert w.site.frame_origins() == []
