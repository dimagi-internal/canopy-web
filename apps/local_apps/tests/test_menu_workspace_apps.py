"""The account menu is one feed (`GET /api/local-apps/menu/`): local apps' items and the workspace apps a person
added, from any workspace they are in. A workspace app's entry opens it, and its pages are its sub-menu."""
from __future__ import annotations

import pytest

from apps.workspace_apps.models import AppInstallation, AppMenuPin, AppRoleGrant
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.workspace_apps import _client, _user

pytestmark = pytest.mark.django_db
J = "application/json"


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


def _menu(user):
    r = _client(user).get("/api/local-apps/menu/")
    assert r.status_code == 200, r.content
    return [i for i in r.json()["items"] if i["kind"] == "workspace"]


def test_apps_from_every_workspace_can_be_added_and_each_opens_with_its_pages_beneath(world):
    choices = _client(world["owner"]).get("/api/local-apps/menu/workspace-apps/").json()
    assert [(c["workspace"], c["key"], c["in_menu"]) for c in choices] == [
        ("dimagi", "hiring", False), ("family", "hiring", False)]
    r = _client(world["owner"]).put("/api/local-apps/menu/workspace-apps/family/hiring")
    assert r.status_code == 200
    (item,) = [i for i in r.json()["items"] if i["kind"] == "workspace"]
    assert (item["app"], item["path"], item["workspace_name"]) == ("family/hiring", "/w/family/apps/hiring", "Family")
    assert len(item["links"]) > 1 and all(link["path"].startswith("/w/family/apps/hiring/") for link in item["links"])
    _client(world["owner"]).put("/api/local-apps/menu/workspace-apps/dimagi/hiring")
    assert [i["app"] for i in _menu(world["owner"])] == ["family/hiring", "dimagi/hiring"]   # the order added
    assert _client(world["owner"]).put("/api/local-apps/menu/workspace-apps/family/hiring").status_code == 200
    assert AppMenuPin.objects.count() == 2                                                     # again: a no-op
    r = _client(world["owner"]).delete("/api/local-apps/menu/workspace-apps/family/hiring")
    assert [i["app"] for i in r.json()["items"] if i["kind"] == "workspace"] == ["dimagi/hiring"]


def test_sub_menu_is_only_the_pages_a_person_may_open(world):
    owner_pages = {link["label"] for link in _client(world["owner"]).put(
        "/api/local-apps/menu/workspace-apps/dimagi/hiring").json()["items"][-1]["links"]}
    viewer_item = _client(world["viewer"]).put("/api/local-apps/menu/workspace-apps/dimagi/hiring").json()["items"][-1]
    assert set(link["label"] for link in viewer_item["links"]) < owner_pages or viewer_item["links"] == []
    AppRoleGrant.objects.create(installation=world["hiring"], user=world["viewer"], role="recruiter",
                                granted_by=world["owner"])
    assert len(_menu(world["viewer"])[0]["links"]) >= len(viewer_item["links"])


def test_strangers_cannot_add_and_lost_access_hides_the_entry(world):
    assert _client(world["outsider"]).put("/api/local-apps/menu/workspace-apps/dimagi/hiring").status_code == 404
    assert _client(world["viewer"]).put("/api/local-apps/menu/workspace-apps/family/hiring").status_code == 404
    _client(world["viewer"]).put("/api/local-apps/menu/workspace-apps/dimagi/hiring")
    world["hiring"].enabled = False
    world["hiring"].save()
    assert _menu(world["viewer"]) == []
    world["hiring"].enabled = True
    world["hiring"].save()
    assert len(_menu(world["viewer"])) == 1
    WorkspaceMembership.objects.filter(user=world["viewer"]).delete()
    assert _menu(world["viewer"]) == []
    assert AppMenuPin.objects.filter(user=world["viewer"]).exists()                            # stored, not shown


def test_an_app_member_adds_the_app_their_scope_names(world):
    guest = _user("guest")
    WorkspaceMembership.objects.create(user=guest, workspace_id="dimagi", role=WorkspaceMembership.GUEST,
                                       scope={"apps": {"hiring": "recruiter"}})
    assert [c["key"] for c in _client(guest).get("/api/local-apps/menu/workspace-apps/").json()] == ["hiring"]
    assert _client(guest).put("/api/local-apps/menu/workspace-apps/dimagi/hiring").status_code == 200
    assert len(_menu(guest)) == 1
