"""'Add to my menu': a person pins a workspace app to their own account menu. Theirs alone, and listed only
while they can still open the app (`api.menu_apps`)."""
from __future__ import annotations

import pytest

from apps.workspace_apps.models import AppMenuPin
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.workspace_apps import _client, _user

pytestmark = pytest.mark.django_db

PIN = "/api/workspace-apps/dimagi/hiring/menu-pin"


def _menu(user):
    r = _client(user).get("/api/workspace-app-menu/")
    assert r.status_code == 200, r.content
    return [(a["workspace"], a["app_key"], a["app_name"], a["workspace_name"]) for a in r.json()]


def test_a_member_pins_and_unpins_an_app_and_only_their_own_menu_changes(world, hiring):
    assert _menu(world["viewer"]) == []
    r = _client(world["viewer"]).put(PIN)
    assert r.status_code == 200 and [a["app_key"] for a in r.json()] == ["hiring"]
    assert _client(world["viewer"]).put(PIN).status_code == 200          # again: a no-op
    assert AppMenuPin.objects.count() == 1
    assert _menu(world["viewer"]) == [("dimagi", "hiring", hiring.name, "Dimagi")]
    assert _menu(world["editor"]) == []                                  # nobody else's menu
    assert _client(world["viewer"]).delete(PIN).json() == []
    assert _client(world["viewer"]).delete(PIN).status_code == 200       # again: a no-op
    assert _menu(world["viewer"]) == []


def test_a_stranger_cannot_pin_and_a_lost_or_switched_off_app_leaves_the_menu(world, hiring):
    assert _client(world["outsider"]).put(PIN).status_code == 404
    assert _client(world["viewer"]).put("/api/workspace-apps/dimagi/nope/menu-pin").status_code == 404
    _client(world["viewer"]).put(PIN)
    hiring.enabled = False
    hiring.save()
    assert _menu(world["viewer"]) == []
    hiring.enabled = True
    hiring.save()
    assert [a[1] for a in _menu(world["viewer"])] == ["hiring"]
    WorkspaceMembership.objects.filter(user=world["viewer"]).delete()
    assert _menu(world["viewer"]) == []                                   # stored, but not shown
    assert AppMenuPin.objects.filter(user=world["viewer"]).exists()


def test_an_app_member_pins_the_app_their_scope_names(world, hiring):
    guest = _user("guest")
    WorkspaceMembership.objects.create(user=guest, workspace=world["ws"], role=WorkspaceMembership.GUEST,
                                       scope={"apps": {"hiring": "recruiter"}})
    assert _client(guest).put(PIN).status_code == 200
    assert [a[1] for a in _menu(guest)] == ["hiring"]
    WorkspaceMembership.objects.filter(user=guest).update(scope={"apps": {}})
    assert _menu(guest) == []
