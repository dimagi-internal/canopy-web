"""The account menu (`/api/account-menu/`): one ordered list a person keeps of what apps offer, every entry treated
alike. Store apps' items are covered in `apps/local_apps/tests/test_local_apps.py` (through these same routes); here,
workspace apps from any workspace, their pages as what shows under them, the person's order and choices, who may
change them, and the one shape every provider answers in."""
from __future__ import annotations

import pytest
from django.test import Client, RequestFactory

from apps.account_menu import providers
from apps.account_menu.models import AccountMenu
from apps.workspace_apps.models import AppInstallation, AppRoleGrant
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_with_password as _user
from tests.fixtures.built_once import built_once
from tests.fixtures.workspace_apps import _client

pytestmark = pytest.mark.django_db
J = "application/json"
M = "/api/account-menu/"
FAMILY, DIMAGI = "workspace:family:hiring", "workspace:dimagi:hiring"


@built_once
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


def _add(user, entry):
    return _client(user).put(f"{M}entries/{entry}")


def _available(user):
    return [(a["group"], a["id"], a["in_menu"]) for a in _client(user).get(f"{M}available/").json()
            if a["id"].startswith("workspace:")]


def test_apps_from_every_workspace_can_be_added_and_each_opens_with_its_pages_beneath(world):
    assert _available(world["owner"]) == [("Dimagi", DIMAGI, False), ("Family", FAMILY, False)]
    r = _add(world["owner"], FAMILY)
    assert r.status_code == 200
    (item,) = r.json()["items"]
    assert (item["id"], item["path"], item["group"], item["choosable"]) == (
        FAMILY, "/w/family/apps/hiring", "Family", True)
    assert len(item["children"]) > 1
    assert all(c["path"] == f"/w/family/apps/hiring/{c['id']}" for c in item["children"])
    assert item["child_menu"] == world["hiring"].manifest.get("menu")         # the app's own grouping
    _add(world["owner"], DIMAGI)
    assert [i["id"] for i in _items(world["owner"])] == [FAMILY, DIMAGI]   # last added goes last
    assert _add(world["owner"], FAMILY).status_code == 200                 # again: a no-op
    assert len(AccountMenu.objects.get(user=world["owner"]).entries) == 2
    r = _client(world["owner"]).delete(f"{M}entries/{FAMILY}")
    assert [i["id"] for i in r.json()["items"]] == [DIMAGI]


def test_a_person_keeps_only_the_pages_they_want_under_an_app(world):
    _add(world["owner"], DIMAGI)
    every = [c["id"] for c in _client(world["owner"]).get(f"{M}entries/{DIMAGI}/children").json()["children"]]
    r = _client(world["owner"]).put(f"{M}entries/{DIMAGI}/children", {"ids": every[:1]}, content_type=J)
    assert [c["id"] for c in r.json()["items"][0]["children"]] == every[:1] and r.json()["items"][0]["chosen"]


def test_what_shows_under_an_app_is_only_the_pages_the_person_may_open(world):
    _add(world["owner"], DIMAGI)
    _add(world["viewer"], DIMAGI)
    owner_pages = {c["id"] for c in _items(world["owner"])[0]["children"]}
    viewer_pages = {c["id"] for i in _items(world["viewer"]) for c in i["children"]}
    assert viewer_pages < owner_pages
    AppRoleGrant.objects.create(installation=world["hiring"], user=world["viewer"], role="recruiter",
                                granted_by=world["owner"])
    assert {c["id"] for c in _items(world["viewer"])[0]["children"]} > viewer_pages


def test_the_person_arranges_their_menu(world):
    _add(world["owner"], DIMAGI)
    _add(world["owner"], FAMILY)
    r = _client(world["owner"]).put(f"{M}order", {"ids": [FAMILY, "nope"]}, content_type=J)
    assert r.status_code == 200
    assert [i["id"] for i in r.json()["items"]] == [FAMILY, DIMAGI]
    assert _items(world["viewer"]) == []                                       # nobody else's menu


def test_strangers_cannot_add_and_lost_access_hides_the_entry(world):
    assert _add(world["outsider"], DIMAGI).status_code == 404
    assert _add(world["viewer"], FAMILY).status_code == 404
    assert _client(world["viewer"]).delete(f"{M}entries/{FAMILY}").status_code == 404
    assert _add(world["viewer"], "nonsense").status_code == 404
    assert not AccountMenu.objects.filter(user__in=[world["outsider"], world["viewer"]]).exists()
    _add(world["viewer"], DIMAGI)
    world["hiring"].enabled = False
    world["hiring"].save()
    assert _items(world["viewer"]) == []
    world["hiring"].enabled = True
    world["hiring"].save()
    assert len(_items(world["viewer"])) == 1
    WorkspaceMembership.objects.filter(user=world["viewer"]).delete()
    assert _items(world["viewer"]) == []
    assert AccountMenu.objects.get(user=world["viewer"]).entries[0]["id"] == DIMAGI   # kept, not shown


def test_an_app_member_adds_the_app_their_scope_names(world):
    guest = _user("guest")
    WorkspaceMembership.objects.create(user=guest, workspace_id="dimagi", role=WorkspaceMembership.GUEST,
                                       scope={"apps": {"hiring": "recruiter"}})
    assert [a[1] for a in _available(guest)] == [DIMAGI]
    assert _add(guest, DIMAGI).status_code == 200
    assert len(_items(guest)) == 1


def test_only_the_person_signed_in(world):
    assert Client().get(M).status_code in (401, 403)
    assert Client().put(f"{M}entries/{DIMAGI}").status_code in (401, 403)


def test_every_provider_answers_in_the_one_shape_with_ids_of_its_own(world):
    """The menu treats every entry alike because every provider hands it the same thing: an `Offer` whose id names
    its provider and is unique, with children unique within it."""
    request = RequestFactory().get(M)
    request.user = world["owner"]
    seen: set[str] = set()
    for provider in providers.PROVIDERS:
        for offer in provider(request):
            assert isinstance(offer, providers.Offer)
            assert offer.id not in seen and offer.id.count(":") >= 2
            seen.add(offer.id)
            assert all(isinstance(c, providers.Child) for c in offer.children)
            assert len({c.id for c in offer.children}) == len(offer.children)
    assert seen
