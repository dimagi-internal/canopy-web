"""Where `/` and `/home` take a person: their one app, when that is all they are in.

`services.app_landing` is the one rule; `/api/me/` carries it as `landing`, and the shell's
`/` and `/home` follow it (docs/architecture/access.md § App members)."""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db

G = WorkspaceMembership.GUEST


def _ws(slug):
    maker = User.objects.get_or_create(username="maker", defaults={"email": "maker@example.org"})[0]
    return Workspace.objects.create(slug=slug, display_name=slug, created_by=maker)


def _user(name):
    return User.objects.create_user(name, f"{name}@example.org", "pw")


def _guest(user, ws, apps):
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=G, scope={"apps": apps})


def test_one_app_member_of_one_app_lands_in_it():
    u = _user("addy")
    _guest(u, _ws("house"), {"home": "household"})
    assert wsvc.app_landing(u) == "/w/house/apps/home/"
    c = Client()
    c.force_login(u)
    assert c.get("/api/me/").json()["landing"] == "/w/house/apps/home/"


def test_two_apps_or_two_workspaces_land_on_home():
    u = _user("bea")
    _guest(u, _ws("house"), {"home": "household", "garden": "helper"})
    assert wsvc.app_landing(u) is None
    v = _user("cal")
    _guest(v, _ws("h1"), {"home": "household"})
    _guest(v, _ws("h2"), {"home": "household"})
    assert wsvc.app_landing(v) is None


def test_any_full_membership_lands_on_home():
    u = _user("dee")
    _guest(u, _ws("house"), {"home": "household"})
    WorkspaceMembership.objects.create(user=u, workspace=_ws("work"), role=WorkspaceMembership.VIEWER)
    assert wsvc.app_landing(u) is None


def test_a_plain_member_and_a_nobody_land_on_home():
    u = _user("eve")
    WorkspaceMembership.objects.create(user=u, workspace=_ws("work"), role=WorkspaceMembership.EDITOR)
    assert wsvc.app_landing(u) is None
    nobody = _user("fay")
    assert wsvc.app_landing(nobody) is None
    c = Client()
    c.force_login(nobody)
    assert c.get("/api/me/").json()["landing"] is None
