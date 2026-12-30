"""Connections reaching agents as MCP servers, from one model (docs/architecture/vault-connections.md).

The catalog (what each provider server and tool is), a lend's tool classes, and the one generator of a turn's
servers (`mcp_manifest.for_turn`) with the runner route that serves it.
"""
from __future__ import annotations

import json
import uuid
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client

from apps.connections import mcp_catalog, mcp_manifest, providers
from apps.connections.models import Connection, ConnectionGrant
from tests.fixtures.built_once import built_once
from tests.fixtures.connections import ShareWorld, sealed_to_owner, sf_app

pytestmark = pytest.mark.django_db

G = "https://www.googleapis.com/auth/"
DRIVE_READ = f"openid {G}userinfo.email {G}drive.readonly"
GOOGLE = providers.get_class("google")


def _tool(server, name):
    return next(t for s in mcp_catalog.servers(GOOGLE) if s.key == server for t in s.tools if t.name == name)


# ---- the catalog ----------------------------------------------------------------------------------------------------

def test_google_declares_its_hosted_servers_with_their_no_confirmation_variant():
    servers = {s.key: s for s in mcp_catalog.servers(GOOGLE)}
    assert set(servers) == {"gmail", "drive", "docs", "sheets", "slides", "calendar"}
    assert servers["drive"].url == "https://drivemcp.googleapis.com/mcp/v1"
    assert all(s.self_url == s.url + "self" for s in servers.values())
    assert f"{G}drive.readonly" in servers["docs"].scopes_supported


@pytest.mark.parametrize(("server", "tool", "cls"), [
    ("gmail", "search_threads", "read"), ("gmail", "create_draft", "change"), ("drive", "trash_file", "delete"),
    ("gmail", "send_message", "reach"), ("drive", "share_file", "reach"), ("docs", "read_doc", "read"),
])
def test_each_tool_has_one_class_from_googles_own_hints(server, tool, cls):
    assert mcp_catalog.tool_class(GOOGLE, _tool(server, tool)) == cls


def test_a_provider_without_a_catalog_has_no_servers():
    assert mcp_catalog.servers(providers.get_class("salesforce")) == ()


def test_clean_classes_orders_and_refuses_unknown():
    assert mcp_catalog.clean_classes(["reach", "read"]) == ["read", "reach"]
    with pytest.raises(ValueError, match="unknown tool class"):
        mcp_catalog.clean_classes(["admin"])


def test_diff_names_each_change():
    old = {"servers": [{"key": "docs", "scopes_supported": ["a"], "tools": [
        {"name": "read_doc", "read_only": True, "destructive": False},
        {"name": "update_doc", "read_only": False, "destructive": False}]}]}
    new = {"servers": [{"key": "docs", "scopes_supported": ["a", "b"], "tools": [
        {"name": "read_doc", "read_only": False, "destructive": False},
        {"name": "comment", "read_only": False, "destructive": False}]},
        {"key": "chat", "tools": []}]}
    assert mcp_catalog.diff(old, new) == [
        "chat: server added", "docs: scopes_supported changed", "docs.comment: tool added",
        "docs.read_doc: hints changed", "docs.update_doc: tool removed"]


def test_the_check_command_fails_on_drift_and_passes_when_equal():
    snapshot = json.loads((mcp_catalog.CATALOG_DIR / "google.json").read_text())
    with mock.patch.object(mcp_catalog, "fetch", return_value=snapshot):
        call_command("mcp_catalog", "google", "--check")
    drifted = json.loads(json.dumps(snapshot))
    drifted["servers"][0]["tools"].pop()
    with mock.patch.object(mcp_catalog, "fetch", return_value=drifted), pytest.raises(CommandError):
        call_command("mcp_catalog", "google", "--check")


# ---- lends and the manifest -----------------------------------------------------------------------------------------

@built_once
def world():
    w = ShareWorld()
    w.gapp = sf_app(w.ws, provider="google", audience="agents")
    return w


def google_conn(world, scopes=DRIVE_READ):
    conn = sealed_to_owner({"agent": world.eva}, world.person, app=world.gapp, scopes=scopes,
                           account_label="eva@dimagi-ai.com", account_id="g-eva", instance_url="")
    return world.shared(conn, agents=[world.eva, world.echo])


def names(entries):
    return {e.name for e in entries}


def test_a_new_lend_gives_read_tools_only_and_the_owner_gets_everything(world):
    google_conn(world)
    lent = {e.name: e for e in mcp_manifest.for_turn(world.echo, None)}
    assert set(lent) == {"google-drive", "google-docs", "google-sheets", "google-slides"}
    drive = lent["google-drive"]
    assert drive.url == "https://drivemcp.googleapis.com/mcp/v1self"
    assert "read_file_content" in drive.allowed_tools and "share_file" in drive.denied_tools
    assert drive.tool_classes == ("read",)
    own = {e.name: e for e in mcp_manifest.for_turn(world.eva, None)}
    assert own["google-drive"].tool_classes == mcp_catalog.CLASSES
    assert not own["google-drive"].denied_tools


def test_a_server_the_scopes_do_not_reach_is_not_offered(world):
    google_conn(world, scopes=f"openid {G}userinfo.email")
    assert mcp_manifest.for_turn(world.eva, None) == []


def test_gmail_is_offered_only_with_a_gmail_scope(world):
    google_conn(world, scopes=f"{DRIVE_READ} {G}gmail.readonly")
    assert "google-gmail" in names(mcp_manifest.for_turn(world.eva, None))


def test_a_connection_made_with_the_people_app_is_offered_no_server(world):
    # A person's Google lent to an agent went through the people client, which Google's MCP servers refuse.
    people = sf_app(world.ws, provider="google", audience="people")
    conn = sealed_to_owner({"user": world.person}, world.person, app=people, scopes=DRIVE_READ,
                           account_label="me@dimagi.com", account_id="g-me", instance_url="")
    world.shared(conn, agents=[world.echo])
    assert mcp_manifest.for_turn(world.echo, None) == []


def test_a_lend_with_no_classes_gives_no_server(world):
    google_conn(world)
    ConnectionGrant.objects.filter(agent=world.echo).update(tool_classes=[])
    assert mcp_manifest.for_turn(world.echo, None) == []


def test_an_ambiguous_provider_is_skipped_not_fatal(world):
    google_conn(world)
    with mock.patch("apps.connections.services.connection_for_agent",
                    side_effect=mcp_manifest.services.ConnectionError("ambiguous", "two")):
        assert mcp_manifest.for_turn(world.echo, None) == []


def test_the_lender_widens_a_lend_and_the_page_shows_it(world):
    conn = google_conn(world)
    c = Client()
    c.force_login(world.person)
    url = f"/api/connections/{conn.pk}/grants/echo/tools"
    r = c.put(url, data={"tool_classes": ["change", "read"]}, content_type="application/json")
    assert r.status_code == 200, r.content
    assert r.json()["agent_tools"] == [{"agent": "echo", "tool_classes": ["read", "change"]}]
    lent = {e.name: e for e in mcp_manifest.for_turn(world.echo, None)}
    assert "create_file" in lent["google-drive"].allowed_tools
    assert c.put(url, data={"tool_classes": ["root"]}, content_type="application/json").status_code == 422
    assert c.put(f"/api/connections/{conn.pk}/grants/eva/tools", data={"tool_classes": []},
                 content_type="application/json").status_code == 404


def test_only_an_admin_of_the_agent_sets_its_classes_and_the_refusal_says_who(world):
    conn = google_conn(world)
    c = Client()
    c.force_login(world.ada)  # an admin of eva (so she sees the connection), not of echo
    r = c.put(f"/api/connections/{conn.pk}/grants/echo/tools", data={"tool_classes": ["read"]},
              content_type="application/json")
    assert r.status_code == 403
    said = r.json()["detail"]
    assert "requires the agent's owner or an admin" in said and world.echo.owner.email in said
    # Word for word the same for an id that names no connection, so it confirms neither the connection nor the lend.
    nothing = c.put(f"/api/connections/{uuid.uuid4()}/grants/echo/tools", data={"tool_classes": ["read"]},
                    content_type="application/json")
    assert nothing.status_code == 403 and nothing.json()["detail"] == said
    assert ConnectionGrant.objects.get(agent=world.echo).tool_classes == ["read"]


def test_an_agent_the_caller_cannot_see_and_a_private_connection_stay_not_found(world):
    conn = google_conn(world)
    put = lambda c, pk, slug: c.put(f"/api/connections/{pk}/grants/{slug}/tools", data={"tool_classes": []},  # noqa: E731
                                    content_type="application/json")
    out = Client()
    out.force_login(User.objects.create_user("out", "out@else.org", "pw"))
    hidden, unknown = put(out, conn.pk, "echo"), put(out, conn.pk, "no-such-agent")
    assert hidden.status_code == unknown.status_code == 404
    assert hidden.json()["detail"] == unknown.json()["detail"]
    # Her own agent, on someone's connection she cannot see: said to be possibly private, as for an unknown id.
    ada = Client()
    ada.force_login(world.ada)
    Connection.objects.filter(pk=conn.pk).update(user=world.person, agent=None)
    theirs, nothing = put(ada, conn.pk, "eva"), put(ada, uuid.uuid4(), "eva")
    assert theirs.status_code == nothing.status_code == 404
    assert "private" in theirs.json()["detail"] and theirs.json()["detail"] == nothing.json()["detail"]


def test_a_turns_temporary_lend_gets_no_mcp_server(world):
    google_conn(world)
    with mock.patch("apps.connections.temporary.for_turn", return_value=object()):
        assert mcp_manifest.for_turn(world.echo, None) == []
        assert mcp_manifest.for_turn(world.eva, None) == []


def test_changing_a_lends_tools_is_recorded_for_the_borrower_as_a_grant_is(world):
    conn = google_conn(world)
    c = Client()
    c.force_login(world.person)
    with mock.patch("apps.connections.services._record_for_grantee") as rec:
        r = c.put(f"/api/connections/{conn.pk}/grants/echo/tools", data={"tool_classes": ["read", "reach"]},
                  content_type="application/json")
    assert r.status_code == 200, r.content
    (call,) = rec.call_args_list
    assert call.args[1:] == ("grant_tools_changed", world.echo) and call.kwargs["classes"] == "read,reach"
