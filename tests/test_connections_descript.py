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
from django.utils import timezone

from apps.connections import services
from apps.connections.models import Connection, ConnectionApp
from apps.connections.providers.base import ProviderError, TokenResponse
from apps.connections.providers.descript import (
    AUTHORIZE_URL,
    MCP_URL,
    REGISTER_URL,
    REVOKE_URL,
    TOKEN_URL,
    USERINFO_URL,
    DescriptProvider,
)
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import vault_key

pytestmark = pytest.mark.django_db

GRANTED = "openid profile email offline_access mcp:call_tool mcp:full_access"


class FakeDescript:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.granted = GRANTED
        self.registered, self.refuse = 0, False
        self.mcp_status = 200
        self.who = {"sub": "user-live-1", "name": "Jo Doe", "email": "Jo@x.test", "email_verified": True}

    def _resp(self, body):
        r = mock.Mock(status_code=200)
        r.json.return_value = body
        return r

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=True, json=None):
        assert allow_redirects is False
        if url == MCP_URL:
            assert headers["Authorization"] == "Bearer d-access" and json["method"] == "initialize"
            r = self._resp({"jsonrpc": "2.0", "id": 1, "result": {}})
            r.status_code = self.mcp_status
            return r
        self.calls.append((url, dict(data or json or {})))
        if url == REGISTER_URL:
            self.registered += 1
            if self.refuse:
                r = self._resp({"error": "invalid_request"})
                r.status_code = 400
                return r
            r = self._resp({"client_id": f"connected-app-{self.registered}", "client_secret": "d-secret"})
            r.status_code = 201
            return r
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


@built_once
def user():
    u = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    vault_key(u)
    w = Workspace.objects.create(slug="w", display_name="W", created_by=u)
    WorkspaceMembership.objects.create(workspace=w, user=u, role=WorkspaceMembership.EDITOR)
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
    url, form = descript.calls[1]
    assert url == TOKEN_URL and form["code_verifier"] and form["client_secret"] == "d-secret"
    conn = Connection.objects.get(provider="descript", user=user)
    assert (conn.account_id, conn.account_label, conn.instance_url) == ("user-live-1", "jo@x.test", "")


def test_a_grant_whose_scope_names_no_mcp_scope_is_kept_when_the_mcp_server_takes_it(descript, user):
    descript.granted = "openid profile email offline_access"
    _connect(user)
    assert Connection.objects.filter(provider="descript", user=user).exists()


def test_a_grant_the_mcp_server_refuses_is_refused_and_revoked(descript, user):
    descript.mcp_status = 403
    _connect(user)
    assert not Connection.objects.filter(provider="descript").exists()
    url, form = descript.calls[-1]
    assert (url, form["token"]) == (REVOKE_URL, "d-refresh")


def test_the_first_connect_registers_the_workspace_and_the_next_uses_it(descript, user):
    _, query = _connect(user)
    url, sent = descript.calls[0]
    assert url == REGISTER_URL and sent["scope"] == GRANTED
    assert sent["redirect_uris"] == [query["redirect_uri"]]
    app = ConnectionApp.objects.get(workspace_id="w", provider="descript")
    assert (app.client_id, app.client_secret, app.configured_by) == ("connected-app-1", "d-secret", user)
    _connect(user)
    assert descript.registered == 1


def test_a_refused_registration_says_so_and_saves_nothing(descript, user):
    descript.refuse = True
    client = Client()
    client.force_login(user)
    resp = client.get(reverse("connections_start", args=["descript", "w"]), {"return_to": "/settings"})
    assert "reason=provider_error" in resp["Location"] and not ConnectionApp.objects.exists()


def test_someone_outside_the_workspace_registers_nothing(descript, user):
    other = get_user_model().objects.create_user(username="x", email="x@x.test")
    vault_key(other)
    client = Client()
    client.force_login(other)
    assert client.get(reverse("connections_start", args=["descript", "w"])).status_code == 404
    assert descript.registered == 0


def test_a_removed_app_still_being_revoked_is_not_replaced(descript, user):
    _connect(user)
    ConnectionApp.objects.update(removed_at=timezone.now())
    with pytest.raises(services.NotConfigured):
        services.app_or_register("w", "descript", "https://x.test/cb", by=user)
    assert descript.registered == 1


def _token():
    return TokenResponse(access_token="d-access", refresh_token="", expires_at=None, instance_url="")


def test_an_unverified_email_is_only_a_label(descript):
    descript.who["email_verified"] = False
    got = DescriptProvider().identity(_token())
    assert (got.label, got.email) == ("jo@x.test", "")


def test_an_mcp_server_that_is_down_is_not_a_refusal(descript):
    from apps.connections.providers.base import ProviderUnavailable
    descript.mcp_status = 503
    with pytest.raises(ProviderUnavailable):
        DescriptProvider().identity(_token())


def test_an_identity_without_a_subject_is_refused(descript):
    descript.who = {"name": "Jo"}
    with pytest.raises(ProviderError):
        DescriptProvider().identity(_token())
