"""Descript as a connection provider, faked at the `requests` boundary and driven through
the browser connect flow: the sign-in names Descript's MCP server, the sealed account is the
userinfo's, and a grant that cannot call the MCP server is refused and revoked."""
from __future__ import annotations

from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from apps.connections.models import Connection
from apps.connections.providers.base import ProviderError, TokenResponse
from apps.connections.providers.descript import (
    AUTHORIZE_URL,
    MCP_URL,
    REVOKE_URL,
    TOKEN_URL,
    USERINFO_URL,
    DescriptProvider,
)
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.connections import sf_app, vault_key

pytestmark = pytest.mark.django_db

GRANTED = "openid profile email offline_access mcp:call_tool mcp:full_access"


class FakeDescript:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.granted = GRANTED
        self.who = {"sub": "user-live-1", "name": "Jo Doe", "email": "Jo@x.test", "email_verified": True}

    def _resp(self, body):
        r = mock.Mock(status_code=200)
        r.json.return_value = body
        return r

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=True):
        self.calls.append((url, dict(data or {})))
        assert allow_redirects is False
        if url == TOKEN_URL:
            return self._resp({"access_token": "d-access", "refresh_token": "d-refresh", "expires_in": 3600,
                               "scope": self.granted})
        assert url == REVOKE_URL
        return self._resp({})

    def get(self, url, headers=None, timeout=None):
        assert url == USERINFO_URL and headers["Authorization"] == "Bearer d-access"
        return self._resp(self.who)


@pytest.fixture(autouse=True)
def descript():
    fake = FakeDescript()
    with mock.patch.multiple("apps.connections.providers.base.requests", post=fake.post, get=fake.get):
        yield fake


@pytest.fixture
def user():
    u = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    vault_key(u)
    w = Workspace.objects.create(slug="w", display_name="W", created_by=u)
    WorkspaceMembership.objects.create(workspace=w, user=u, role=WorkspaceMembership.EDITOR)
    sf_app(w, provider="descript", client_id="connected-app-1", secret="d-secret")
    return u


def _connect(user):
    client = Client()
    client.force_login(user)
    start = client.get(reverse("connections_start", args=["descript", "w"]), {"return_to": "/settings"})
    assert start.status_code == 302, start.content
    url = urlparse(start["Location"])
    query = {k: v[0] for k, v in parse_qs(url.query).items()}
    client.get(reverse("connections_callback", args=["descript", "w"]), {"code": "c", "state": query["state"]})
    return f"{url.scheme}://{url.netloc}{url.path}", query


def test_a_person_connects_the_account_they_allowed(descript, user):
    endpoint, query = _connect(user)
    assert endpoint == AUTHORIZE_URL
    assert (query["resource"], query["scope"], query["code_challenge_method"]) == (MCP_URL, GRANTED, "S256")
    url, form = descript.calls[0]
    assert url == TOKEN_URL and form["code_verifier"] and form["client_secret"] == "d-secret"
    conn = Connection.objects.get(provider="descript", user=user)
    assert (conn.account_id, conn.account_label, conn.instance_url) == ("user-live-1", "jo@x.test", "")


def test_a_grant_that_cannot_call_the_mcp_server_is_refused_and_revoked(descript, user):
    descript.granted = "openid profile offline_access"
    _connect(user)
    assert not Connection.objects.filter(provider="descript").exists()
    url, form = descript.calls[-1]
    assert (url, form["token"]) == (REVOKE_URL, "d-refresh")


def _token():
    return TokenResponse(access_token="d-access", refresh_token="", expires_at=None, instance_url="")


def test_an_unverified_email_is_only_a_label(descript):
    descript.who["email_verified"] = False
    got = DescriptProvider().identity(_token())
    assert (got.label, got.email) == ("jo@x.test", "")


def test_an_identity_without_a_subject_is_refused(descript):
    descript.who = {"name": "Jo"}
    with pytest.raises(ProviderError):
        DescriptProvider().identity(_token())
