"""Tests for GET/PATCH /api/me/presence-preference/.

Registered on the same `common_router` as /api/me/ so it inherits session
auth — see apps/common/api.py.
"""
import pytest
from django.contrib.auth import get_user_model
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def user(client):
    u = get_user_model().objects.create_user(username="p@x.com", email="p@x.com")
    client.force_login(u)
    return u


def test_defaults_to_visible(client, user):
    response = client.get("/api/me/presence-preference/")
    assert response.status_code == 200
    assert response.json() == {"show_presence": True}


def test_opting_out_persists(client, user):
    patch = client.patch(
        "/api/me/presence-preference/",
        data={"show_presence": False},
        content_type="application/json",
    )
    assert patch.status_code == 200
    assert patch.json() == {"show_presence": False}
    assert client.get("/api/me/presence-preference/").json() == {"show_presence": False}


def test_opting_back_in_persists(client, user):
    client.patch(
        "/api/me/presence-preference/",
        data={"show_presence": False},
        content_type="application/json",
    )
    client.patch(
        "/api/me/presence-preference/",
        data={"show_presence": True},
        content_type="application/json",
    )
    assert client.get("/api/me/presence-preference/").json() == {"show_presence": True}


def test_requires_authentication(client):
    assert client.get("/api/me/presence-preference/").status_code in (401, 403)
