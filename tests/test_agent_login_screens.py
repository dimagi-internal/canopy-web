"""A screen an agent's own login opens uses the agent's own connection, the one its runs use, and
never a second sign-in of the login's (`apps/connections/agent_logins.py`)."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.common.encryption import encrypt_secret
from apps.connections import access_sources, agent_logins, server_key
from apps.connections.models import Connection, TemporaryAccess
from apps.dynamic_views import services as view_services
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.connection_calls import Salesforce, TokensWorld
from tests.fixtures.connections import FakeSF, sealed_to_owner

pytestmark = pytest.mark.django_db

START = "/auth/connections/salesforce/w/start/"
DECL = {"provider": "salesforce", "as": "viewer", "reads": [{"method": "GET", "path": "query"}], "writes": []}


@pytest.fixture
def w():
    server_key.use_software_key_for_tests(ec.generate_private_key(ec.SECP256R1()))
    world = TokensWorld()
    world.login = User.objects.create_user("eva-login", "eva@dimagi-ai.com", "pw")
    WorkspaceMembership.objects.create(workspace=world.ws, user=world.login, role=WorkspaceMembership.EDITOR)
    world.eva.user = world.login
    world.eva.save(update_fields=["user"])
    world.view = view_services.create(
        workspace_id="w", project=None, user=world.person,
        data={"title": "Leads", "code": "function View() { return <div/>; }", "connections": [DECL]})
    world.client = Client()
    world.client.force_login(world.login)
    yield world
    server_key.use_software_key_for_tests(None)


def _connect(w, owner, **fields):
    conn = sealed_to_owner(owner, w.person, app=w.app, server_use=True, **fields)
    agents = [owner["agent"]] if "agent" in owner else []
    return w.shared(conn, agents=agents, canopy_web=server_key.thumbprint())


def _grant(w, user):
    return TemporaryAccess.objects.create(
        app=w.app, user=user, provider="salesforce", account_id="00Dorg/005user", scopes="api refresh_token",
        token=encrypt_secret("00D!grant"), refresh_token=encrypt_secret("5Aep_grant"),
        instance_url="https://dimagi.my.salesforce.com", access_expires_at=timezone.now() + timedelta(minutes=30),
        expires_at=timezone.now() + timedelta(days=1))


def _call(w, client=None):
    body = {"method": "GET", "path": "query", "query": {"q": "SELECT Id FROM Lead"},
            "surface": {"kind": "view", "id": w.view.pk, "version": w.view.version}}
    return (client or w.client).post("/api/connections/salesforce/request", json.dumps(body),
                                     content_type="application/json")


def _bearer(call):
    return call["headers"]["Authorization"].removeprefix("Bearer ")


def test_its_screens_run_on_the_agents_connection(w):
    _connect(w, {"agent": w.eva})
    with FakeSF(), Salesforce() as sf:
        r = _call(w)
    assert r.status_code == 200, r.content
    assert _bearer(sf.calls[0]) == "00D!access_1"


def test_a_sign_in_made_for_the_login_before_is_not_used(w):
    _grant(w, w.login)
    with Salesforce() as sf:
        r = _call(w)
    assert r.status_code == 409 and r.json()["error"] == "not_connected" and sf.calls == []
    _connect(w, {"agent": w.eva})
    with FakeSF(), Salesforce() as sf:
        assert _call(w).status_code == 200
    assert _bearer(sf.calls[0]) != "00D!grant"


def test_not_connected_says_it_is_the_agent_that_is_not(w):
    r = _call(w)
    detail = r.json()["detail"]
    assert r.json()["error"] == "not_connected" and "accounts page" in detail and w.eva.name in detail
    assert "Allow Salesforce" not in detail and "Settings" not in detail
    assert "/auth/connections/salesforce/w/start/" in r.json()["connect_url"]


def test_switched_off_for_canopy_web_says_who_turns_it_on(w):
    conn = _connect(w, {"agent": w.eva})
    Connection.objects.filter(pk=conn.pk).update(server_use=False)
    with FakeSF(), Salesforce() as sf:
        r = _call(w)
    assert r.json()["error"] == "server_use_off" and "admin of" in r.json()["detail"] and sf.calls == []


@pytest.mark.parametrize("method", ["get", "post"])
def test_the_login_is_never_granted_one_of_its_own(w, method):
    r = getattr(w.client, method)(START, {"temporary": "1", "for_screens": "1", "minutes": "1440",
                                          "return_to": "/w/w/apps/sales"})
    assert r.status_code == 302 and "own_agent=eva" in r["Location"]
    assert r["Location"].startswith("/w/w/connections/salesforce/allow?")


def test_my_connections_names_the_agent_i_am_and_nothing_for_a_person(w):
    assert w.client.get("/api/connections/").json()["own_agent"] == {
        "slug": "eva", "name": w.eva.name, "workspace": "w"}
    person = Client()
    person.force_login(w.person)
    assert person.get("/api/connections/").json()["own_agent"] is None


def test_a_person_never_gets_an_agents_connection(w):
    """Even the agent's owner: only the agent's own login is the agent."""
    _connect(w, {"agent": w.eva})
    person = Client()
    person.force_login(w.person)
    with Salesforce() as sf:
        r = _call(w, person)
    assert r.json()["error"] == "not_connected" and "Allow Salesforce" in r.json()["detail"] and sf.calls == []


def test_a_connection_lent_to_the_agent_is_not_used(w):
    """A lend's tool classes bind runs; a screen's writes would not be held to them."""
    conn = sealed_to_owner({"agent": w.echo}, w.person, app=w.app, server_use=True)
    w.shared(conn, agents=[w.echo, w.eva], canopy_web=server_key.thumbprint())
    with Salesforce() as sf:
        assert _call(w).json()["error"] == "not_connected"
    assert sf.calls == []


def test_the_test_connection_answers_only_while_its_switch_is_on(w):
    _connect(w, {"user": w.login})
    with Salesforce() as sf:
        assert _call(w).json()["error"] == "not_connected"
    assert sf.calls == []
    w.eva.test_vault_key = True
    w.eva.save(update_fields=["test_vault_key"])
    with FakeSF(), Salesforce():
        assert _call(w).status_code == 200


def test_google_screens_are_unchanged(w):
    assert agent_logins.agent_for(w.login, "google", "w") is None


def test_a_workspace_the_agent_cannot_connect_in_is_unchanged(w):
    assert agent_logins.agent_for(w.login, "salesforce", "w") == w.eva
    assert agent_logins.agent_for(w.login, "salesforce", "elsewhere") is None


def test_a_write_is_recorded_against_the_agent(w):
    conn = _connect(w, {"agent": w.eva})
    assert agent_logins.connection(w.eva, "salesforce") == conn
    assert access_sources.ConnectionSource(conn).subject.owner == "agent:eva"
