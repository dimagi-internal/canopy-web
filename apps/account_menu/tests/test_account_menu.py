"""The account menu (`/api/account-menu/`): one list every kind of app adds to, arranged by its person. Local apps'
items are covered in `apps/local_apps/tests/test_local_apps.py` (through these same routes); here, workspace apps
from any workspace, their pages as a sub-menu, the person's order, and who may change it."""
from __future__ import annotations

import pytest
from django.test import Client

from apps.workspace_apps.models import AppInstallation, AppMenuPin, AppRoleGrant
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.workspace_apps import _client, _user

pytestmark = pytest.mark.django_db
J = "application/json"
M = "/api/account-menu/"


@pytest.fixture()
def world():
    owner, viewer, outsider = _user("owner"), _user("viewer"), _user("outsider")
    for slug, name in (("dimagi", "Dimagi"), ("family", "Family")):
        ws = Workspace.objects.create(slug=slug, display_name=name, created_by=owner)
        WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=viewer, workspace_id="dimagi", role=WorkspaceMembership.VIEWER)
    for ws in ("dimagi", "family"):
        r = _client(owner).post(f"/api/workspace-apps/{ws}/", {"template": "hiring"}, content_type=J)
        assert r.status_code == 201, r.content
    return {"owner": owner, "viewer": viewer, "outsider": outsider,
            "hiring": AppInstallation.objects.get(workspace_id="dimagi", key="hiring")}


def _items(user):
    r = _client(user).get(M)
    assert r.status_code == 200, r.content
    return r.json()["items"]


def _add(user, ws, key="hiring"):
    return _client(user).put(f"{M}entries/workspace:{ws}:{key}")


def _remove(user, ws, key="hiring"):
    return _client(user).delete(f"{M}entries/workspace:{ws}:{key}")


def _available(user):
    return [(a["group"], a["id"], a["in_menu"]) for a in _client(user).get(f"{M}available/").json()]


def test_apps_from_every_workspace_can_be_added_and_each_opens_with_its_pages_beneath(world):
    assert _available(world["owner"]) == [
        ("Dimagi", "workspace:dimagi:hiring", False), ("Family", "workspace:family:hiring", False)]
    r = _add(world["owner"], "family")
    assert r.status_code == 200
    (item,) = r.json()["items"]
    assert (item["id"], item["kind"], item["path"], item["workspace_name"]) == (
        "workspace:family:hiring", "workspace", "/w/family/apps/hiring", "Family")
    assert len(item["pages"]) > 1 and all(p["path"] == f"/w/family/apps/hiring/{p['slug']}" for p in item["pages"])
    assert item["page_menu"] == world["hiring"].manifest.get("menu")              # the app's own grouping
    assert item["settings_path"] == "/w/family/apps/hiring"
    _add(world["owner"], "dimagi")
    assert [i["id"] for i in _items(world["owner"])] == ["workspace:family:hiring", "workspace:dimagi:hiring"]
    assert _add(world["owner"], "family").status_code == 200 and AppMenuPin.objects.count() == 2   # again: no-op
    assert [a[2] for a in _available(world["owner"])] == [True, True]
    r = _remove(world["owner"], "family")
    assert [i["id"] for i in r.json()["items"]] == ["workspace:dimagi:hiring"]


def test_the_sub_menu_is_only_the_pages_the_person_may_open(world):
    _add(world["owner"], "dimagi")
    _add(world["viewer"], "dimagi")
    owner_pages = {p["slug"] for p in _items(world["owner"])[0]["pages"]}
    viewer_pages = {p["slug"] for i in _items(world["viewer"]) for p in i["pages"]}
    assert viewer_pages < owner_pages
    AppRoleGrant.objects.create(installation=world["hiring"], user=world["viewer"], role="recruiter",
                                granted_by=world["owner"])
    assert {p["slug"] for p in _items(world["viewer"])[0]["pages"]} > viewer_pages


def test_the_person_arranges_their_menu(world):
    _add(world["owner"], "dimagi")
    _add(world["owner"], "family")
    r = _client(world["owner"]).put(f"{M}order", {"ids": ["workspace:family:hiring", "nope"]}, content_type=J)
    assert r.status_code == 200
    assert [i["id"] for i in r.json()["items"]] == ["workspace:family:hiring", "workspace:dimagi:hiring"]
    _remove(world["owner"], "family")
    _add(world["owner"], "family")                       # back in: still first, as they arranged it
    assert [i["id"] for i in _items(world["owner"])][0] == "workspace:family:hiring"
    assert _items(world["viewer"]) == []                 # nobody else's menu


def test_strangers_cannot_add_and_lost_access_hides_the_entry(world):
    assert _add(world["outsider"], "dimagi").status_code == 404
    assert _add(world["viewer"], "family").status_code == 404
    assert _remove(world["viewer"], "family").status_code == 404
    assert _client(world["viewer"]).put(f"{M}entries/nonsense").status_code == 404
    _add(world["viewer"], "dimagi")
    world["hiring"].enabled = False
    world["hiring"].save()
    assert _items(world["viewer"]) == []
    world["hiring"].enabled = True
    world["hiring"].save()
    assert len(_items(world["viewer"])) == 1
    WorkspaceMembership.objects.filter(user=world["viewer"]).delete()
    assert _items(world["viewer"]) == []
    assert AppMenuPin.objects.filter(user=world["viewer"]).exists()          # stored, not shown


def test_an_app_member_adds_the_app_their_scope_names(world):
    guest = _user("guest")
    WorkspaceMembership.objects.create(user=guest, workspace_id="dimagi", role=WorkspaceMembership.GUEST,
                                       scope={"apps": {"hiring": "recruiter"}})
    assert [a[1] for a in _available(guest)] == ["workspace:dimagi:hiring"]
    assert _add(guest, "dimagi").status_code == 200
    assert len(_items(guest)) == 1


def test_only_the_person_signed_in(world):
    assert Client().get(M).status_code in (401, 403)
    assert Client().put(f"{M}entries/workspace:dimagi:hiring").status_code in (401, 403)
