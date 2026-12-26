"""An invite's link is given to a browser, never to a bearer token or an MCP call.

What an agent's tool answers is kept in its transcript, and the token IS the invite's link. The
people who use the link (the Members page, the app-member form, Home) are in a browser.
"""
from __future__ import annotations

import pytest
from django.core import mail
from django.test import Client, override_settings
from django.utils import timezone

from apps.common.views_debug import DEBUG_SESSION_MARKER
from apps.tokens.models import PersonalToken
from apps.workspaces.models import WorkspaceInvite
from tests.fixtures.accounts import logged_in, owned_workspace, user_named
from tests.fixtures.http_calls import post_json
from tests.fixtures.mcp_calls import as_pat_of, call_tool

pytestmark = pytest.mark.django_db
INVITEE = "newcomer@dimagi.com"
INVITES = "/api/workspaces/linkers/invites/"
MINE = "/api/workspaces/invites/mine"


@pytest.fixture
def owner():
    user = user_named("linkowner")
    owned_workspace("linkers", user)
    return user


def _invite_row():
    return WorkspaceInvite.objects.get(email=INVITEE)


def _let_email_again():
    WorkspaceInvite.objects.update(last_emailed_at=None)


def _bearer(user) -> dict:
    raw, _row = PersonalToken.create_for_user(user=user, label="t")
    return {"HTTP_AUTHORIZATION": f"Bearer {raw}"}


def _assert_no_link(answer):
    assert "token" not in answer
    assert _invite_row().token not in str(answer)


def test_mcp_answers_never_carry_the_link(owner):
    with as_pat_of(owner):
        created = call_tool("create_invite", {"slug": "linkers", "email": INVITEE})
        assert created["email"] == INVITEE and created["role"] == "viewer"
        _assert_no_link(created)
        listed = call_tool("list_invites", {"slug": "linkers"})["result"]
        assert [i["email"] for i in listed] == [INVITEE]
        _assert_no_link(listed[0])
        before = _invite_row().token
        _let_email_again()
        fresh = call_tool("reissue_invite", {"slug": "linkers", "invite_id": created["id"]})
        assert _invite_row().token != before, "the link was still renewed"
        _assert_no_link(fresh)
    with as_pat_of(user_named("newcomer")):
        mine = call_tool("my_invites")["result"]
        assert [i["workspace_slug"] for i in mine] == ["linkers"]
        _assert_no_link(mine[0])


def test_a_bearer_token_over_rest_gets_no_link(owner):
    auth = _bearer(owner)
    created = post_json(Client(**auth), INVITES, {"email": INVITEE})
    assert created.status_code == 201
    _assert_no_link(created.json())
    _assert_no_link(Client(**auth).get(INVITES).json()[0])
    _let_email_again()
    _assert_no_link(post_json(Client(**auth), f"{INVITES}{created.json()['id']}/reissue").json())
    _assert_no_link(Client(**_bearer(user_named("newcomer"))).get(MINE).json()[0])


@pytest.mark.parametrize("minted", [False, True], ids=["signed in", "minted from a token"])
def test_a_browser_still_gets_the_link_everywhere(owner, minted):
    def browser(user):
        c = logged_in(user)
        if minted:
            session = c.session
            session[DEBUG_SESSION_MARKER] = {"minted_at": timezone.now().isoformat()}
            session.save()
        return c

    c = browser(owner)
    created = post_json(c, INVITES, {"email": INVITEE}).json()
    assert created["token"] == _invite_row().token
    assert c.get(INVITES).json()[0]["token"] == _invite_row().token
    _let_email_again()
    fresh = post_json(c, f"{INVITES}{created['id']}/reissue").json()
    assert fresh["token"] == _invite_row().token != created["token"]
    assert browser(user_named("newcomer")).get(MINE).json()[0]["token"] == _invite_row().token


@override_settings(CANOPY_EMAIL_ENABLED=True)
def test_an_agents_invite_is_still_emailed_with_its_link(owner):
    with as_pat_of(owner):
        created = call_tool("create_invite", {"slug": "linkers", "email": INVITEE})
    assert created["email_status"] == "sent"
    assert f"/invite/{_invite_row().token}" in mail.outbox[-1].body
