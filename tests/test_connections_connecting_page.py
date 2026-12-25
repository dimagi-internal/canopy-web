"""Finishing a sign-in shows a page at once: the browser's own load of the callback gets "Connecting…", which
reloads the same address with `go=1`; that request does the work."""
from __future__ import annotations

import html
import re
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from apps.connections.models import Connection
from apps.connections.providers.google import GoogleProvider
from apps.connections.providers.salesforce import SalesforceProvider
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import FakeGoogle, FakeSF, sf_app, vault_key

pytestmark = pytest.mark.django_db


@built_once
def c() -> Client:
    """Signed in as a member of `w`, which has a Salesforce app."""
    person = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    vault_key(person)
    ws = Workspace.objects.create(slug="w", display_name="W", created_by=person)
    WorkspaceMembership.objects.create(workspace=ws, user=person, role=WorkspaceMembership.EDITOR)
    sf_app(ws)
    client = Client()
    client.force_login(person)
    return client


def test_a_browser_sees_the_page_first_and_its_reload_connects(c):
    with FakeSF():
        start = c.get(reverse("connections_start", args=["salesforce", "w"]), {"return_to": "/settings"})
        state = parse_qs(urlparse(start["Location"]).query)["state"][0]
        page = c.get(reverse("connections_callback", args=["salesforce", "w"]), {"code": "c0de", "state": state},
                     headers={"Sec-Fetch-Mode": "navigate"})
        assert page.status_code == 200
        assert "Connecting Salesforce" in page.content.decode()
        assert (page["Cache-Control"], page["Referrer-Policy"]) == ("no-store", "no-referrer")
        assert not Connection.objects.exists()  # nothing exchanged, the state still good

        url = html.unescape(re.search(r'content="0;url=([^"]+)"', page.content.decode()).group(1))
        done = c.get(url, headers={"Sec-Fetch-Mode": "navigate"})
    assert done.status_code == 302 and "just_connected=1" in done["Location"]
    assert Connection.objects.count() == 1


def test_the_page_escapes_what_the_address_carries(c):
    page = c.get(reverse("connections_callback", args=["salesforce", "w"]),
                 {"code": '"><script>x</script>', "state": "s"},
                 headers={"Sec-Fetch-Mode": "navigate"}).content.decode()
    assert "<script" not in page


def test_a_declined_sign_in_lands_without_the_page(c):
    r = c.get(reverse("connections_callback", args=["salesforce", "w"]), {"error": "access_denied", "state": "s"},
              headers={"Sec-Fetch-Mode": "navigate"})
    assert r.status_code == 302


def test_what_a_grant_reaches_is_said_once_per_area():
    g = FakeGoogle.G
    assert GoogleProvider.reach_of(("openid", f"{g}gmail.readonly", f"{g}gmail.send", f"{g}drive.readonly",
                                    f"{g}documents")) == ["Gmail", "Drive (read only)", "Docs"]
    assert SalesforceProvider.reach_of(("api", "refresh_token")) == ["Whatever this Salesforce user can see and change"]
    assert SalesforceProvider.reach_of(("id",)) == []


def test_every_scope_a_google_workspace_may_choose_has_an_area():
    assert set(GoogleProvider.scope_choices) <= set(GoogleProvider.scope_areas)
