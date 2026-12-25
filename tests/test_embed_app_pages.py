"""A workspace app's page framed on a registered host site (`/embed/app`), and its host events.

The properties under test (docs/architecture/embedding-app-pages.md):

* the shell is framable by exactly the site's registered origins, and is a 404 without them, as the
  chat's is; the page's own sandbox lists the site among its ancestors only when asked by name;
* the site's chat token is exchanged for one that reaches ONE app's own use routes and nothing else
  (not the chat, not another app, not a draft), only for a person who may open the page on canopy,
  only for a site registered in the app's workspace, and never for a contact;
* `host_events` is validated, carried through a workspace's changes untouched, and adding one is an
  admin's change to publish.
"""
from __future__ import annotations

import copy
from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.contacts.models import Contact
from apps.tokens.models import AppCredential, ContactToken, DelegatedToken
from apps.workspace_apps import manifest as mf
from apps.workspace_apps import overlay, template_diff
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import bearer_headers as _bearer
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

J = "application/json"
ACE = "https://labs.connect.dimagi.com"

APP = {
    "key": "library", "name": "Library", "version": "1",
    "roles": {"curator": {"capability": "content.write"}},
    "collections": {"program": {"read": "member", "fields": {"name": {"type": "text", "required": True}}}},
    "actions": {"add_program": {"role": "member", "op": "create", "collection": "program", "input": ["name"]}},
    "pages": [
        {"slug": "program", "title": "Program", "audience": "member", "code": "function View() { return <div/>; }"},
        {"slug": "curate", "title": "Curate", "audience": "member", "role": "curator",
         "code": "function View() { return <div/>; }"},
        {"slug": "about", "title": "About", "audience": "public", "code": "function View() { return <div/>; }"},
    ],
    "host_events": [{"name": "start-run", "label": "Start a build run",
                     "description": "The program's generated documents, to start a run.",
                     "payload_schema": {"type": "object", "required": ["program_id"]}}],
}
OTHER = {**copy.deepcopy(APP), "key": "other", "name": "Other"}
OTHER.pop("host_events")


@built_once
def world():
    owner = User.objects.create_user("owner", "owner@dimagi.com", "pw")
    viewer = User.objects.create_user("viewer", "viewer@dimagi.com", "pw")
    stranger = User.objects.create_user("stranger", "stranger@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=owner)
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=owner)
    for w in (ws, elsewhere):
        WorkspaceMembership.objects.create(user=owner, workspace=w, role=WorkspaceMembership.OWNER)
        WorkspaceMembership.objects.create(user=viewer, workspace=w, role=WorkspaceMembership.VIEWER)
    c = Client()
    c.force_login(owner)
    for slug, m in (("connect", APP), ("connect", OTHER), ("elsewhere", APP)):
        r = c.post(f"/api/workspace-apps/{slug}/", {"manifest": m}, content_type=J)
        assert r.status_code == 201, r.content
    site = AppCredential.create_credential(name="ace-web", created_by=owner, workspace=ws)
    site.allowed_frame_origins = [ACE]
    site.save(update_fields=["allowed_frame_origins"])
    return dict(owner=owner, viewer=viewer, stranger=stranger, ws=ws, elsewhere=elsewhere, site=site)


def _site_token(world, user=None, **kw):
    raw, _ = DelegatedToken.issue(app=world["site"], user=user or world["viewer"], ttl_seconds=600, **kw)
    return raw


def _exchange(raw, workspace="connect", key="library", page="program"):
    return Client().post("/api/embed/app-token", {"workspace": workspace, "key": key, "page": page},
                         content_type=J, **_bearer(raw))


# --- the manifest's host_events -----------------------------------------------------------------


def _with_events(events):
    m = copy.deepcopy(APP)
    m["host_events"] = events
    return m


def test_host_events_are_kept_normalised_only_when_declared():
    out = mf.validate(APP)
    assert out["host_events"] == APP["host_events"]
    assert "host_events" not in mf.validate(OTHER)
    assert "host_events" not in mf.validate(_with_events([]))


EVENT = {"name": "start-run", "label": "Start", "description": "Starts a run."}


@pytest.mark.parametrize("events,needle", [
    ("start-run", "list"),
    ([{**EVENT, "name": f"e{i}"} for i in range(mf.MAX_HOST_EVENTS + 1)], "at most"),
    ([{**EVENT, "name": "Start"}], "name"),
    ([{**EVENT, "name": "1start"}], "name"),
    ([{**EVENT, "name": "start_run"}], "name"),
    ([{**EVENT, "name": "a" + "b" * 41}], "name"),
    ([EVENT, EVENT], "twice"),
    ([{**EVENT, "label": ""}], "label"),
    ([{**EVENT, "description": " "}], "description"),
    ([{**EVENT, "payload_schema": ["object"]}], "payload_schema"),
    ([{**EVENT, "payload_schema": {"x": "y" * (mf.MAX_HOST_EVENT_SCHEMA_BYTES + 1)}}], "kB"),
    ([{**EVENT, "target": "https://evil.example"}], "takes name"),
    (["start-run"], "object"),
])
def test_a_bad_host_event_is_refused_naming_what_is_wrong(events, needle):
    with pytest.raises(ValueError, match=needle):
        mf.validate(_with_events(events))


def test_a_name_of_41_characters_is_the_longest_allowed():
    assert mf.validate(_with_events([{**EVENT, "name": "a" + "b" * 40}]))["host_events"][0]["name"] == "a" + "b" * 40


def test_a_workspace_change_carries_host_events_unchanged():
    template = mf.validate(APP)
    op = overlay.new_op({"op": "set_setting", "key": "nope", "value": "x"})  # quarantined, harmless
    composed, _ = overlay.compose(template, [op, overlay.new_op({"op": "set_page", "page": "program", "title": "P"})])
    assert composed["host_events"] == template["host_events"]


def test_adding_a_host_event_is_an_admins_change_and_dropping_one_is_not():
    before, after = mf.validate(OTHER), mf.validate({**OTHER, "host_events": APP["host_events"]})
    assert any("send data to a site that frames them: start-run" in c for c in template_diff.changes(before, after))
    assert not any("frames them" in c for c in template_diff.changes(after, before))


def test_the_app_page_reads_what_it_may_send(world):
    c = Client()
    c.force_login(world["viewer"])
    assert c.get("/api/workspace-apps/connect/library").json()["host_events"][0]["name"] == "start-run"
    assert c.get("/api/workspace-apps/connect/other").json()["host_events"] == []


# --- the shell ----------------------------------------------------------------------------------


def _shell(query="app=ace-web&ws=connect&key=library&page=program"):
    return Client().get(f"/embed/app?{query}")


def test_the_shell_is_framed_only_by_the_sites_registered_origins(world):
    r = _shell()
    assert r.status_code == 200
    assert r["Content-Security-Policy"] == f"frame-ancestors {ACE}"
    assert "X-Frame-Options" not in r


def test_no_registered_origins_means_no_shell(world):
    AppCredential.objects.filter(pk=world["site"].pk).update(allowed_frame_origins=[])
    assert _shell().status_code == 404


@pytest.mark.parametrize("query", [
    "app=nope&ws=connect&key=library&page=program",          # no such site
    "app=ace-web&ws=elsewhere&key=library&page=program",     # the site is not registered there
    "app=ace-web&ws=connect&key=library",                    # no page
    "app=ace-web&ws=connect&key=Library&page=program",       # not a key
    "app=ace-web&ws=connect&key=library&page=pro%22gram",   # not a page slug
    "ws=connect&key=library&page=program",                   # no site at all
])
def test_anything_else_is_a_404(world, query):
    assert _shell(query).status_code == 404


def test_a_revoked_site_has_no_shell(world):
    AppCredential.objects.filter(pk=world["site"].pk).update(revoked_at=timezone.now())
    assert _shell().status_code == 404


def test_the_loader_is_served_beside_the_widget(world):
    assert Client().get("/embed/app.js").status_code in (200, 503)  # 503 = the frontend is not built here


def test_the_pages_sandbox_admits_the_site_as_an_ancestor_only_when_named(world):
    plain = Client().get("/dynamic-views/frame/")["Content-Security-Policy"]
    named = Client().get("/dynamic-views/frame/?canopy_embed=ace-web&canopy_embed_ws=connect")["Content-Security-Policy"]
    wrong_ws = Client().get("/dynamic-views/frame/?canopy_embed=ace-web&canopy_embed_ws=elsewhere")["Content-Security-Policy"]
    assert ACE not in plain and ACE not in wrong_ws
    ancestors = next(d for d in named.split("; ") if d.startswith("frame-ancestors"))
    assert ACE in ancestors


# --- the exchange -------------------------------------------------------------------------------


def test_a_member_exchanges_the_sites_token_for_one_apps(world):
    raw = _site_token(world)
    r = _exchange(raw)
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["viewer_email"] == "viewer@dimagi.com"
    tok = DelegatedToken.lookup(body["token"])
    assert tok.app_scope == "connect/library" and tok.app_id == world["site"].pk and tok.user == world["viewer"]


def test_the_app_token_never_outlives_the_sites(world):
    raw, site_tok = DelegatedToken.issue(app=world["site"], user=world["viewer"], ttl_seconds=60)
    tok = DelegatedToken.lookup(_exchange(raw).json()["token"])
    assert tok.expires_at <= site_tok.expires_at
    assert tok.assurance == site_tok.assurance


def test_the_app_token_dies_with_the_sites_registration(world):
    app_raw = _exchange(_site_token(world)).json()["token"]
    AppCredential.objects.filter(pk=world["site"].pk).update(revoked_at=timezone.now())
    assert Client().get("/api/workspace-apps/connect/library", **_bearer(app_raw)).status_code == 401


def test_a_page_whose_role_they_lack_is_refused(world):
    r = _exchange(_site_token(world), page="curate")
    assert r.status_code == 403
    assert "curator" in r.json()["detail"]
    assert _exchange(_site_token(world, user=world["owner"]), page="curate").status_code == 200


@pytest.mark.parametrize("kw", [{"page": "about"}, {"page": "nope"}, {"key": "nope"}, {"workspace": "elsewhere"}])
def test_a_public_page_a_missing_one_and_another_workspace_are_refused(world, kw):
    assert _exchange(_site_token(world), **kw).status_code == 404


def test_someone_outside_the_workspace_is_refused(world):
    assert _exchange(_site_token(world, user=world["stranger"])).status_code == 404


def test_a_contact_is_refused(world):
    contact = Contact.objects.create(workspace=world["ws"], email="v@example.org")
    raw, _ = ContactToken.issue(app=world["site"], contact=contact, ttl_seconds=600)
    assert _exchange(raw).status_code == 401


def test_only_a_sites_token_is_exchanged(world):
    c = Client()
    c.force_login(world["viewer"])
    session_only = c.post("/api/embed/app-token", {"workspace": "connect", "key": "library", "page": "program"},
                          content_type=J)
    assert session_only.status_code == 403
    panel = _site_token(world, own_panel=True)
    assert _exchange(panel).status_code == 403


def test_an_app_token_cannot_exchange_again(world):
    app_raw = _exchange(_site_token(world)).json()["token"]
    r = _exchange(app_raw)
    assert r.status_code == 403
    assert r.json()["detail"].startswith("not_delegable")


def test_a_site_registered_elsewhere_is_refused(world):
    other_site = AppCredential.create_credential(name="ace-web", created_by=world["owner"], workspace=world["elsewhere"])
    other_site.allowed_frame_origins = [ACE]
    other_site.save(update_fields=["allowed_frame_origins"])
    raw, _ = DelegatedToken.issue(app=other_site, user=world["viewer"], ttl_seconds=600)
    assert _exchange(raw).status_code == 404
    assert _exchange(raw, workspace="elsewhere").status_code == 200


# --- what the app token reaches -----------------------------------------------------------------


@built_once
def app_token(world):
    r = _exchange(_site_token(world))
    assert r.status_code == 200, r.content
    return r.json()["token"]


def test_it_draws_the_app_reads_and_acts_as_the_visitor(world, app_token):
    c, auth = Client(), _bearer(app_token)
    assert c.get("/api/workspace-apps/connect/library", **auth).status_code == 200
    made = c.post("/api/workspace-apps/connect/library/actions/add_program", {"input": {"name": "Smallholder"}},
                  content_type=J, **auth)
    assert made.status_code == 200, made.content
    rows = c.get("/api/workspace-apps/connect/library/query", {"collection": "program"}, **auth)
    assert rows.status_code == 200 and rows.json()[0]["name"] == "Smallholder"
    assert c.get(f"/api/workspace-apps/connect/library/records/{made.json()['id']}/history", **auth).status_code == 200
    # The tenant form of the same routes, under the app's own workspace.
    assert c.get("/api/w/connect/workspace-apps/connect/library", **auth).status_code == 200


@pytest.mark.parametrize("method,path", [
    ("get", "/api/workspace-apps/connect/other"),                      # another app, same workspace
    ("get", "/api/workspace-apps/elsewhere/library"),                  # the same key, another workspace
    ("get", "/api/w/elsewhere/workspace-apps/connect/library"),        # the tenant form, another tenant
    ("get", "/api/workspace-apps/connect/library/query?collection=program&draft=1"),  # a draft
    ("get", "/api/workspace-apps/connect/library/query?collection=program&as_public=true"),
    ("get", "/api/workspace-apps/connect/library/guide"),
    ("get", "/api/workspace-apps/connect/library/grants"),
    ("post", "/api/workspace-apps/connect/library/draft"),
    ("post", "/api/workspace-apps/connect/library/links/x/1"),
    ("post", "/api/workspace-apps/connect/library/ai/complete"),
    ("get", "/api/workspace-apps/connect/"),
    ("get", "/api/embed/agents"),                                      # not even the site's chat
    ("get", "/api/canopy-sessions/"),
    ("get", "/api/me/"),
    ("post", "/api/embed/app-token"),
])
def test_it_reaches_nothing_else(app_token, method, path):
    r = getattr(Client(), method)(path, content_type=J, **_bearer(app_token))
    assert r.status_code == 403, (path, r.status_code)
    assert r.json()["detail"].startswith("not_delegable")


def test_the_sites_own_token_still_does_not_reach_the_app(world):
    r = Client().get("/api/workspace-apps/connect/library", **_bearer(_site_token(world)))
    assert r.status_code == 403
    assert r.json()["detail"].startswith("not_delegable")


def test_an_expired_app_token_is_a_401(world, app_token):
    DelegatedToken.objects.filter(app_scope="connect/library").update(expires_at=timezone.now() - timedelta(seconds=1))
    assert Client().get("/api/workspace-apps/connect/library", **_bearer(app_token)).status_code == 401


def test_a_bundle_pages_files_admit_the_site_as_an_ancestor_only_when_named(world):
    from django.test import RequestFactory

    from apps.workspace_apps import bundles

    rf = RequestFactory()
    plain = bundles.csp(rf.get("/app-bundles/x/a.html"), "a" * 64)
    named = bundles.csp(rf.get("/app-bundles/x/a.html?canopy_embed=ace-web&canopy_embed_ws=connect"), "a" * 64)
    assert ACE not in plain
    assert ACE in next(d for d in named.split("; ") if d.startswith("frame-ancestors"))
