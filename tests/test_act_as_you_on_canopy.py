"""An agent acts AS the person who started its turn, on canopy-web, only under an act-as-you
permission they approved with their passkey (`apps/harness/act_as.py`).

The rules this file pins:

* no token without a passkey-confirmed approval — made for THIS request, in the person's
  own browser (a session cookie, a step-up window, the person's PAT: none is enough);
* 30 minutes from the passkey touch, never extended;
* the token dies with the turn it was asked from;
* a read grant refuses every write; a write grant still never reaches the excluded routes
  (one list, `act_as.EXCLUDED_*`), over REST or MCP;
* only the turn's own asker: the agent never names the person, and a stored token, a
  confined turn, a contact's, canopy's own or an unverified asker's turn asks no one;
* the token is returned once, and only its hash is kept;
* every request is attributed "<agent> as <person>", and every transition is an event.
"""
from __future__ import annotations

import datetime as dt
import inspect
import json
import re
import uuid

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from fastmcp.exceptions import ToolError

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.common.token_hash import hash_token
from apps.contacts.models import Contact
from apps.events.models import Event
from apps.harness import act_as, caller_tokens, turn_agent_tokens, turn_asker
from apps.harness.models import ActAsGrant, Runner, RunnerAssignment, Turn
from apps.mcp import api_tools
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.models import MCPAuditLog
from apps.mcp.server import mcp
from apps.approvals import cards
from apps.approvals.models import ApprovalDelivery, ApprovalRequest
from apps.passkeys.testing import grant_step_up
from apps.tokens.models import PersonalToken
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import give_passkey
from tests.fixtures.route_views import route_views
from tests.token_helpers import bearer_headers
from tests.fixtures.accounts import logged_in as _browser
from tests.fixtures.mcp_calls import as_token as _mcp_as, tool_names as _tool_names
from tests.fixtures.turns import asked_turn, box_login as _login

pytestmark = pytest.mark.django_db
M = WorkspaceMembership
JJ = "jj@dimagi.com"
REQUESTS = "/api/me/act-as-requests/"
APPROVALS = "/api/approvals/"


@built_once
def w():
    ws = a_workspace()
    jj = User.objects.create_user("jj", JJ, "pw")
    wsvc.ensure_member(ws, jj, M.OWNER)
    col = User.objects.create_user("col", "col@dimagi.com", "pw")
    wsvc.ensure_member(ws, col, M.EDITOR)
    hal_login = User.objects.create_user("hal-agent", "hal@dimagi-ai.com", "pw")
    wsvc.ensure_member(ws, hal_login, M.EDITOR)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=jj, user=hal_login)
    box = Runner.objects.create(name="cloud-ec2-1", kind=Runner.CLOUD, owner=jj, workspace=ws,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    RunnerAssignment.objects.create(agent=hal, runner=box, rank=0)
    eva_login = User.objects.create_user("eva-agent", "eva@dimagi-ai.com", "pw")
    wsvc.ensure_member(ws, eva_login, M.EDITOR)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=jj, user=eva_login)
    RunnerAssignment.objects.create(agent=eva, runner=box, rank=1)
    passkey = give_passkey(jj)
    give_passkey(col)
    return {"ws": ws, "jj": jj, "col": col, "hal": hal, "eva": eva, "box": box, "passkey": passkey}


def _turn(w, *, by=None, assurance="session", agent=None, **kw):
    if kw.get("chat_session") is not None:
        agent = None  # a chat turn's agent is its session's
    else:
        agent = agent or w["hal"]
    kw.setdefault("status", Turn.RUNNING)
    kw.setdefault("claimed_by", w["box"])
    return asked_turn(w["jj"] if by is None else by, agent=agent, prompt="tidy my board",
                      initiator_assurance=assurance, **kw)


def _ask(login: str, scope="either", reason="Move my three stale tasks to Done", **extra):
    return Client().post(REQUESTS, json.dumps({"reason": reason, "scope": scope, **extra}),
                         content_type="application/json", **bearer_headers(login))


def _status(login: str, grant_id):
    return Client().get(f"{REQUESTS}{grant_id}", **bearer_headers(login))


def _collect(login: str, grant_id):
    return Client().post(f"{REQUESTS}{grant_id}/collect", **bearer_headers(login))


def _approval(grant_id) -> ApprovalRequest:
    """The personal approval the ask filed (`agent.act_as`), addressed to the person alone."""
    return ApprovalRequest.objects.get(idempotency_key=f"agent.act_as:{grant_id}")


def _begin(browser, grant_id):
    return browser.post(f"{APPROVALS}{_approval(grant_id).pk}/approve/begin")


def _finish(browser, grant_id, credential, scope):
    return browser.post(f"{APPROVALS}{_approval(grant_id).pk}/approve/finish",
                        json.dumps({"credential": credential, "choice": scope}), content_type="application/json")


def _decline(browser, grant_id):
    return browser.post(f"{APPROVALS}{_approval(grant_id).pk}/decide", json.dumps({"decision": "decline"}),
                        content_type="application/json")


def _approve(w, grant_id, scope="write", *, user=None, passkey=None):
    """The person's browser, on the request's approval page: begin, sign the challenge with their
    passkey, finish with the scope they pick."""
    browser = _browser(user or w["jj"])
    started = _begin(browser, grant_id)
    assert started.status_code == 200, started.content
    return _finish(browser, grant_id, (passkey or w["passkey"]).get(started.json()["options"]), scope)


def _live_token(w, scope="write", *, turn=None):
    """Ask, approve, collect: (token, grant, turn login)."""
    turn = turn or _turn(w)
    login = _login(w, turn)
    asked = _ask(login, scope="either" if scope != "read" else "read")
    assert asked.status_code == 201, asked.content
    gid = asked.json()["id"]
    assert _approve(w, gid, scope).status_code == 200
    token = _collect(login, gid).json()["token"]
    assert token and token.startswith(act_as.PREFIX)
    return token, ActAsGrant.objects.get(pk=gid), login


# --- asking: only the turn's own asker ------------------------------------------------------


def test_the_agent_asks_and_canopy_works_out_the_person_from_its_turn(
        w, monkeypatch, django_capture_on_commit_callbacks):
    pushed = []
    monkeypatch.setattr("apps.approvals.channel_push.send_to_user",
                        lambda user, **kw: pushed.append((user.email, kw["url"])) or 1)
    with django_capture_on_commit_callbacks(execute=True):
        r = _ask(_login(w, _turn(w)))
    assert r.status_code == 201, r.content
    body = r.json()
    approval = _approval(body["id"])
    assert body["status"] == "pending" and body["approve_url"].endswith(f"/approvals/{approval.pk}")
    grant = ActAsGrant.objects.get(pk=body["id"])
    assert (grant.person, grant.agent, grant.requested_scope) == (w["jj"], w["hal"], "either")
    # The ask is a personal approval addressed to Jonathan alone, sent like every approval.
    assert (approval.kind, approval.for_user, approval.requested_by_agent) == ("agent.act_as", w["jj"], w["hal"])
    assert pushed == [(JJ, f"/approvals/{approval.pk}")]
    # It is on their Settings / feed list.
    listed = _browser(w["jj"]).get(REQUESTS).json()
    assert [row["id"] for row in listed] == [body["id"]]
    assert listed[0]["reason"] == "Move my three stale tasks to Done"


def test_the_approval_links_the_person_to_the_session_asking(w):
    chat = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"])
    asked = _ask(_login(w, _turn(w, chat_session=chat)))
    assert asked.status_code == 201, asked.content
    approval = _approval(asked.json()["id"])
    card = _browser(w["jj"]).get(f"{APPROVALS}{approval.pk}").json()
    assert card["session_url"] == f"/w/{w['ws'].slug}/sessions/{chat.pk}"
    assert cards.build(approval, viewer=w["col"])["session_url"] == ""  # may not read that session
    assert cards.build(approval)["session_url"] == ""


def test_the_person_is_always_the_turns_asker_never_one_the_agent_names(w):
    """A colleague's turn: the request is the colleague's to decide, whatever the body says."""
    r = _ask(_login(w, _turn(w, by=w["col"])), person=JJ, email=JJ)
    assert r.status_code == 201, r.content
    grant = ActAsGrant.objects.get(pk=r.json()["id"])
    assert grant.person == w["col"]
    # Jonathan cannot approve it — it is not his.
    assert _begin(_browser(w["jj"]), grant.pk).status_code == 404


def test_naming_someone_else_on_behalf_is_refused(w):
    r = Client().post(REQUESTS, json.dumps({"reason": "x", "scope": "read"}),
                      content_type="application/json",
                      HTTP_X_CANOPY_ON_BEHALF_OF="col@dimagi.com", **bearer_headers(_login(w, _turn(w))))
    assert r.status_code == 403


def test_a_stored_token_asks_no_one(w):
    raw, _ = PersonalToken.create_for_user(user=w["hal"].user, label="canopy-pat")
    r = _ask(raw)
    assert r.status_code == 403 and "no one to act as" in r.json()["detail"]


def test_the_persons_own_pat_asks_no_one(w):
    raw, _ = PersonalToken.create_for_user(user=w["jj"], label="laptop")
    assert _ask(raw).status_code == 403


@pytest.mark.parametrize("change", [
    {"capability": "ask"},                                          # a confined (caller's) turn
    {"initiator_kind": "system", "initiator_assurance": "internal"},  # canopy started it
    {"initiator_assurance": "host_signed"},                          # an unverified asker
    {"status": Turn.DONE},                                       # not executing
])
def test_confined_canopys_unverified_or_finished_turns_ask_no_one(w, change):
    turn = _turn(w)
    login = _login(w, turn)
    Turn.objects.filter(pk=turn.pk).update(**change)
    r = _ask(login)
    assert r.status_code == 403 and "no one to act as" in r.json()["detail"]


def test_a_contacts_turn_asks_no_one(w):
    """A contact has no canopy account (and no passkey): nobody to act as."""
    contact = Contact.objects.create(workspace=w["ws"], email="llo@example.org")
    turn = _turn(w)
    login = _login(w, turn)
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="contact", initiator_user=None,
                                           initiator_contact=contact, initiator_assurance="dmarc")
    assert _ask(login).status_code == 403


def test_a_person_with_no_passkey_is_not_asked(w):
    w["jj"].passkeys.all().delete()
    r = _ask(_login(w, _turn(w)))
    assert r.status_code == 403 and "no passkey" in r.json()["detail"]


def test_one_request_waits_per_turn(w):
    login = _login(w, _turn(w))
    assert _ask(login).status_code == 201
    assert _ask(login).status_code == 409


# --- approving: a fresh passkey touch for THIS request, in the browser ---------------------


def test_no_token_until_the_person_approves_with_their_passkey(w):
    login = _login(w, _turn(w))
    gid = _ask(login).json()["id"]
    pending = _status(login, gid).json()
    assert pending["status"] == "pending" and pending["token"] is None and pending["token_ready"] is False
    early = _collect(login, gid)
    assert early.status_code == 409 and "has not decided" in early.json()["detail"]
    assert _approve(w, gid, "read").status_code == 200
    approved = _status(login, gid).json()
    assert approved["status"] == "approved" and approved["scope"] == "read"
    assert _collect(login, gid).json()["token"].startswith(act_as.PREFIX)


def test_reading_the_status_never_uses_up_the_token(w):
    """However often it is read, by any login that may collect, the token waits for the explicit call."""
    turn = _turn(w)
    login = _login(w, turn)
    gid = _ask(login).json()["id"]
    assert _approve(w, gid, "read").status_code == 200
    for _ in range(3):
        read = _status(login, gid).json()
        assert (read["status"], read["token"], read["token_ready"]) == ("approved", None, True)
    listed = Client().get(REQUESTS, **bearer_headers(login)).json()
    assert [r["token_ready"] for r in listed] == [True] and "token" not in listed[0]
    got = _collect(login, gid).json()
    assert got["token"].startswith(act_as.PREFIX) and got["token_ready"] is False
    again = _collect(login, gid)                                    # still once
    assert again.status_code == 409 and "already" in again.json()["detail"]
    assert _status(login, gid).json()["token_ready"] is False


def test_only_the_logins_that_could_read_the_token_may_collect_it(w):
    turn = _turn(w)
    login = _login(w, turn)
    gid = _ask(login).json()["id"]
    _approve(w, gid)
    raw, _ = PersonalToken.create_for_user(user=w["jj"], label="laptop")
    for other in (_login(w, turn), _login(w, _turn(w, agent=w["eva"])), raw):
        assert _collect(other, gid).status_code == 404
    assert _browser(w["jj"]).post(f"{REQUESTS}{gid}/collect").status_code == 404
    assert _collect(login, gid).status_code == 200


@pytest.mark.parametrize("end", ["declined", "stopped", "expired"])
def test_collecting_a_request_that_is_over_says_which_way_it_ended(w, end):
    login = _login(w, _turn(w))
    gid = _ask(login).json()["id"]
    if end == "declined":
        assert _decline(_browser(w["jj"]), gid).status_code == 200
    else:
        _approve(w, gid)
        if end == "stopped":
            Client().post(f"{REQUESTS}{gid}/stop", **bearer_headers(login))
        else:
            ActAsGrant.objects.filter(pk=gid).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    r = _collect(login, gid)
    assert r.status_code == 409 and end in r.json()["detail"], r.content
    assert not ActAsGrant.objects.get(pk=gid).token_hash


def test_the_canopy_command_line_still_collects_with_its_status_read(w):
    """Its releases so far store the token the read returns, so none is lost. Nothing else gets one that way: not
    another client, nor a tool call that carries the header along."""
    login = _login(w, _turn(w))
    gid = _ask(login).json()["id"]
    _approve(w, gid)
    for client in ("curl/8.5", "canopy-client-react/3", "my-canopy-cli/1"):
        read = Client().get(f"{REQUESTS}{gid}", HTTP_X_CANOPY_CLIENT=client, **bearer_headers(login)).json()
        assert read["token"] is None and read["token_ready"] is True
    # `canopy api <address>` is the same program with the same header; it asks for no particular answer.
    for accept in ({}, {"HTTP_ACCEPT": "*/*"}, {"HTTP_ACCEPT": "text/html, application/json"}):
        plain = Client().get(f"{REQUESTS}{gid}", HTTP_X_CANOPY_CLIENT="canopy-cli/0.2.1198", **accept,
                             **bearer_headers(login)).json()
        assert plain["token"] is None and plain["token_ready"] is True
    act_as_status = {"HTTP_X_CANOPY_CLIENT": "canopy-cli/0.2.1198", "HTTP_ACCEPT": "application/json"}
    mine = _browser(w["jj"]).get(f"{REQUESTS}{gid}", **act_as_status).json()
    assert mine["token"] is None
    read = Client().get(f"{REQUESTS}{gid}", **act_as_status, **bearer_headers(login)).json()
    assert read["token"].startswith(act_as.PREFIX)
    assert _collect(login, gid).status_code == 409


# --- what it never reaches, said before the person is asked --------------------------------


#: The words of `act_as.NEVER_REACHES` that say each reason a request can be refused for, by how the words begin.
SAID_AS = {
    "pairing a machine": [
        "pairing or enrolling a machine, and the calls a machine makes for itself", "runner credentials",
        "the runner protocol and runner credentials"],
    "vault values": [
        "the person's vault key", "workspace vaults: their values, members and keys",
        "an agent's vault, credentials and keys", "filling an agent's secret", "the key of an app's encrypted data"],
    "making, rotating": [
        "minting, listing or revoking the person's tokens and authorized apps",
        "minting or rotating an agent's canopy token", "making a test person (it mints a login into a vault)",
        "rotating a share token", "minting a share token", "a Slack configuration token"],
    "passkeys": ["the person's passkeys and passkey step-up"],
    "approvals": [
        "act-as-you permissions themselves",
        "approval requests: a yes or no is the person's own, never an agent's as them",
        "act-as-you permissions on host sites (host grants)", "a host site's panel, where host grants are confirmed",
        "accepting an agent's use of the person's account", "credentials the person delegated to agents"],
    "memory settings": ["the person's own memory switches, collections and grants"],
    "accepting an invitation": ["accepting an invitation into a workspace"],
    "a conversation's keys": [
        "the person's conversation keys", "a conversation's key copies and secrets", "sealed attachments",
        "permanently deleting a session's content"],
    "a workspace's host sites": [
        "host sites and the keys they sign visitors with",
        "a host site is reached only under that site's own act-as-you permission"],
    "managing canopy learning": [
        "managing canopy learning: a person as themselves or an admin agent in its own turn (apps/brain/actor.py)"],
    "starting or ending": [
        "opening or ending a recording", "deleting a meeting", "asking an agent for help with a meeting"],
    "apps on": [
        "installing an app on the person's computer", "the agents the person's apps may reach",
        "what the person's own account menu holds", "what the person agreed to for an app on their computer"],
    "anything canopy's own tools": [],
}


def test_every_reason_a_permission_refuses_is_in_the_plain_list():
    """A new exclusion fails here until the list a person and an agent read before asking covers it."""
    reasons = {*act_as.EXCLUDED_PREFIXES.values(), *act_as.EXCLUDED_PATTERNS.values(), *act_as.PERSON_ONLY.values(),
               *act_as.EXCLUDED_TOOLS.values()}
    assert {r for said in SAID_AS.values() for r in said} == reasons
    assert len(act_as.NEVER_REACHES) == len(SAID_AS)
    for begins, words in zip(SAID_AS, act_as.NEVER_REACHES, strict=True):
        assert words.startswith(begins)


@pytest.mark.guard
def test_the_ask_its_answer_and_the_approval_page_say_what_it_never_reaches(w):
    from apps.api.api import api

    tool = " ".join(api.get_openapi_schema()["paths"][REQUESTS]["post"]["description"].split())
    asked = _ask(_login(w, _turn(w)), reason="create a test machine's pairing invitation").json()
    plan = " ".join(_browser(w["jj"]).get(f"{APPROVALS}{_approval(asked['id']).pk}").json()["plan"])
    assert asked["never_reaches"] == list(act_as.NEVER_REACHES)
    for words in act_as.NEVER_REACHES:
        assert words in tool and words in plan
    assert "bound_actions" in tool and "bound_actions" in asked["advice"]
    bound = _ask(_login(w, _turn(w, agent=w["eva"])), scope="read",
                 bound_actions=[{"kind": "route", "method": "GET", "path": "/api/me/"}]).json()
    assert bound["bound_actions"] and bound["advice"] == ""


@pytest.mark.guard
@pytest.mark.parametrize("method,path,not_said", [
    ("POST", "/api/private-runners/", "enrolling a machine"),
    ("POST", "/api/harness/runners/r1/workspaces", "enrolling a machine"),
    ("POST", "/api/recipes/runs/r1/share", "share links"),
    ("PUT", "/api/agents/hal/host-sites/labs", "anything on them"),
])
def test_the_plain_list_claims_nothing_a_write_permission_does_reach(method, path, not_said):
    assert act_as.route_refusal(method, path, "write", is_tool=True) is None
    assert not [words for words in act_as.NEVER_REACHES if not_said in words]


def test_a_session_cookie_or_a_step_up_window_alone_does_not_approve(w):
    gid = _ask(_login(w, _turn(w))).json()["id"]
    browser = _browser(w["jj"])
    grant_step_up(browser)  # a passkey touch for something else, minutes ago
    r = _finish(browser, gid, {"id": "x"}, "write")
    assert r.status_code == 400  # no ceremony begun for THIS request
    assert ActAsGrant.objects.get(pk=gid).status == "pending"


def test_a_ceremony_begun_for_one_request_cannot_approve_another(w):
    first = _ask(_login(w, _turn(w))).json()["id"]
    second = _ask(_login(w, _turn(w, agent=w["eva"]))).json()["id"]
    browser = _browser(w["jj"])
    options = _begin(browser, first).json()["options"]
    r = _finish(browser, second, w["passkey"].get(options), "write")
    assert r.status_code == 400
    assert ActAsGrant.objects.get(pk=second).status == "pending"


def test_someone_elses_passkey_does_not_approve(w):
    gid = _ask(_login(w, _turn(w))).json()["id"]
    stranger = give_passkey(w["col"])
    browser = _browser(w["jj"])
    options = _begin(browser, gid).json()["options"]
    r = _finish(browser, gid, stranger.get(options), "write")
    assert r.status_code == 400


@pytest.mark.parametrize("action", ["approve/begin", "approve/finish"])
def test_approving_refuses_every_token(w, action):
    gid = _ask(_login(w, _turn(w))).json()["id"]
    raw, _ = PersonalToken.create_for_user(user=w["jj"], label="laptop")
    r = Client().post(f"{APPROVALS}{_approval(gid).pk}/{action}", json.dumps({"credential": {}, "choice": "write"}),
                      content_type="application/json", **bearer_headers(raw))
    assert r.status_code == 403
    assert ActAsGrant.objects.get(pk=gid).status == "pending"


def test_the_agent_neither_sees_nor_decides_the_persons_approval(w):
    login = _login(w, _turn(w))
    gid = _ask(login).json()["id"]
    aid = _approval(gid).pk
    assert Client().get(f"{APPROVALS}{aid}", **bearer_headers(login)).status_code == 404
    r = Client().post(f"{APPROVALS}{aid}/decide", json.dumps({"decision": "decline"}),
                      content_type="application/json", **bearer_headers(login))
    assert r.status_code == 404
    assert all(row["id"] != aid for row in Client().get(APPROVALS, **bearer_headers(login)).json())
    assert ActAsGrant.objects.get(pk=gid).status == "pending"


def test_a_read_request_cannot_be_granted_write(w):
    gid = _ask(_login(w, _turn(w)), scope="read").json()["id"]
    assert _approve(w, gid, "write").status_code == 422


def test_decline(w):
    login = _login(w, _turn(w))
    gid = _ask(login).json()["id"]
    assert _decline(_browser(w["jj"]), gid).status_code == 200
    body = _status(login, gid).json()
    assert body["status"] == "declined" and body["token"] is None


def test_an_unanswered_request_lapses_after_ten_minutes(w):
    login = _login(w, _turn(w))
    gid = _ask(login).json()["id"]
    ActAsGrant.objects.filter(pk=gid).update(request_expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert _status(login, gid).json()["status"] == "expired"
    browser = _browser(w["jj"])
    assert _begin(browser, gid).status_code == 409


# --- the token: once, 30 minutes, dies with the turn ---------------------------------------


def test_the_token_is_returned_once_and_only_its_hash_is_kept(w):
    token, grant, login = _live_token(w)
    again = _status(login, grant.pk).json()
    assert again["status"] == "approved" and again["token"] is None
    grant.refresh_from_db()
    assert grant.token_hash == hash_token(token)
    assert token not in json.dumps(list(ActAsGrant.objects.values()), default=str)


def test_only_the_login_that_asked_reads_it(w):
    turn = _turn(w)
    login = _login(w, turn)
    gid = _ask(login).json()["id"]
    _approve(w, gid)
    other_login = _login(w, turn)  # another login for the same turn
    assert _status(other_login, gid).status_code == 404
    # The person's browser reads it, never with the token.
    mine = _browser(w["jj"]).get(f"{REQUESTS}{gid}").json()
    assert mine["status"] == "approved" and mine["token"] is None
    assert _collect(login, gid).json()["token"]  # still uncollected: the asker gets it


def test_the_token_signs_in_as_the_person(w):
    token, grant, _ = _live_token(w)
    r = Client().get("/api/me/attention/", **bearer_headers(token))
    assert r.status_code == 200, r.content


def test_thirty_minutes_from_the_touch_never_extended(w):
    token, grant, login = _live_token(w)
    assert grant.expires_at - grant.approved_at == dt.timedelta(minutes=30)
    end = grant.expires_at
    for _ in range(3):  # use, re-read, try to approve again: the end never moves
        Client().get("/api/me/attention/", **bearer_headers(token))
        _status(login, grant.pk)
        assert _begin(_browser(w["jj"]), grant.pk).status_code == 409
    grant.refresh_from_db()
    assert grant.expires_at == end
    ActAsGrant.objects.filter(pk=grant.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    r = Client().get("/api/me/attention/", **bearer_headers(token))
    assert r.status_code == 401 and "30 minutes" in r.json()["detail"]
    assert ActAsGrant.objects.get(pk=grant.pk).status == "expired"


def test_the_token_dies_with_the_turn(w):
    token, grant, _ = _live_token(w)
    Turn.objects.filter(pk=grant.turn_id).update(status=Turn.DONE)
    r = Client().get("/api/me/attention/", **bearer_headers(token))
    assert r.status_code == 401 and "turn" in r.json()["detail"]


def test_approval_after_the_turn_ended_is_refused(w):
    turn = _turn(w)
    gid = _ask(_login(w, turn)).json()["id"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert _begin(_browser(w["jj"]), gid).status_code == 409


@pytest.mark.parametrize("who", ["agent", "person"])
def test_stop_ends_it_at_once(w, who):
    token, grant, login = _live_token(w)
    caller = Client(**bearer_headers(login)) if who == "agent" else _browser(w["jj"])
    assert caller.post(f"{REQUESTS}{grant.pk}/stop").json()["status"] == "stopped"
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 401


def test_an_unknown_token_signs_in_as_no_one(w):
    assert Client().get("/api/me/attention/", **bearer_headers(act_as.PREFIX + "nope")).status_code == 401


# --- what it reaches -------------------------------------------------------------------------


def test_a_read_grant_reads_and_refuses_every_write(w):
    token, _, _ = _live_token(w, "read")
    assert Client().get("/api/agents/hal/", **bearer_headers(token)).status_code == 200
    r = Client().patch("/api/agents/hal/turn-mode", json.dumps({"turn_mode": "auto"}),
                       content_type="application/json", **bearer_headers(token))
    assert r.status_code == 403 and "read-only" in r.json()["detail"]


def test_a_write_grant_writes_as_the_person(w):
    token, _, _ = _live_token(w, "write")
    r = Client().patch("/api/agents/hal/turn-mode", json.dumps({"turn_mode": "auto"}),
                       content_type="application/json", **bearer_headers(token))
    assert r.status_code == 200, r.content


EXCLUDED_UNDER_WRITE = [
    ("GET", "/api/tokens/"),
    ("DELETE", "/api/tokens/1/"),
    ("POST", "/api/agents/hal/canopy-token"),
    ("POST", "/api/agents/hal/pat-rotation/rotate"),
    ("GET", "/api/people/me/memory-collections/"),
    ("PUT", "/api/people/me/grants/1/collection/"),
    ("GET", "/api/passkeys/"),
    ("POST", "/api/passkeys/step-up/begin"),
    ("DELETE", "/api/passkeys/1"),
    ("GET", "/api/vault/keyset"),
    ("PUT", "/api/agents/hal/vault/zk/values"),
    ("GET", "/api/canopy-sessions/my-keys"),
    ("POST", "/api/canopy-sessions/00000000-0000-4000-8000-000000000001/key-copies"),
    ("GET", REQUESTS),
    ("POST", f"{REQUESTS}00000000-0000-4000-8000-000000000001/stop"),
    ("DELETE", "/api/me/host-grants/1"),
    ("POST", "/api/me/agent-login-requests/1/accept"),
    ("POST", "/api/runner-device-keys/1/approve"),
    ("POST", "/api/harness/runners/00000000-0000-4000-8000-000000000001/mint"),
    ("POST", "/api/w/{ws}/tokens/"),  # the tenant URL is the same route
    ("GET", "/api/vaults/00000000-0000-4000-8000-000000000001/zk"),
    ("PUT", "/api/vaults/00000000-0000-4000-8000-000000000001/zk/values"),
    ("POST", "/api/vaults/00000000-0000-4000-8000-000000000001/zk/wraps"),
    ("POST", "/api/vaults/00000000-0000-4000-8000-000000000001/members"),
    ("DELETE", "/api/vaults/00000000-0000-4000-8000-000000000001/secrets/X"),
    ("GET", "/api/vaults/00000000-0000-4000-8000-000000000001/log"),
    ("PATCH", "/api/workspaces/{ws}/host-sites/1"),
]


@pytest.mark.parametrize("method,path", EXCLUDED_UNDER_WRITE)
def test_a_write_grant_never_reaches_the_excluded_routes(w, method, path):
    token, _, _ = _live_token(w, "write")
    path = path.replace("{ws}", w["ws"].slug)
    r = Client().generic(method, path, "{}", content_type="application/json", **bearer_headers(token))
    assert r.status_code in (401, 403), (method, path, r.status_code)
    if r.status_code == 403:
        assert "act-as-you permission" in r.json()["detail"]


def test_a_write_grant_sets_up_a_project_vault_but_never_its_values_or_a_runner(w):
    """A vault's STRUCTURE is the one vault family act-as reaches (`act_as.VAULT_STRUCTURE`):
    an agent makes a project's vault and attaches it as its person. Values, keys, members
    and a runner attachment stay theirs alone."""
    from apps.agents.models import AgentProject, Vault  # noqa: PLC0415

    project = AgentProject.objects.create(agent=w["eva"], ext_id="P1", name="Sales", workspace=w["ws"],
                                          handle="sales")
    token, _, _ = _live_token(w, "write")
    c, h, ws = Client(), bearer_headers(token), w["ws"].slug

    made = c.post(f"/api/workspaces/{ws}/vaults", json.dumps({"name": "Sales publishing"}),
                  content_type="application/json", **h)
    assert made.status_code == 200, made.content
    vid = made.json()["vault_id"]
    assert Vault.objects.get(pk=vid).workspace == w["ws"]
    assert c.get(f"/api/workspaces/{ws}/vaults", **h).status_code == 200
    assert c.get(f"/api/vaults/{vid}", **h).status_code == 200

    attached = c.post(f"/api/vaults/{vid}/attachments", json.dumps({"project": f"{ws}/{project.handle}"}),
                      content_type="application/json", **h)
    assert attached.status_code == 200, attached.content
    assert [a["project"] for a in attached.json()["attachments"]] == [f"{ws}/sales"]

    runner = c.post(f"/api/vaults/{vid}/attachments", json.dumps({"runner": str(w["box"].pk)}),
                    content_type="application/json", **h)
    assert runner.status_code == 403 and "never attaches a runner" in runner.json()["detail"]

    for method, path in (("PUT", f"/api/vaults/{vid}/zk/values"), ("POST", f"/api/vaults/{vid}/zk/enable"),
                         ("POST", f"/api/vaults/{vid}/members"), ("GET", f"/api/vaults/{vid}/log")):
        r = c.generic(method, path, "{}", content_type="application/json", **h)
        assert r.status_code == 403 and "act-as-you permission" in r.json()["detail"], (method, path)

    aid = attached.json()["attachments"][0]["id"]
    assert c.delete(f"/api/vaults/{vid}/attachments/{aid}", **h).status_code == 200


def test_a_read_grant_lists_vaults_but_makes_none(w):
    token, _, _ = _live_token(w, "read")
    h, ws = bearer_headers(token), w["ws"].slug
    assert Client().get(f"/api/workspaces/{ws}/vaults", **h).status_code == 200
    r = Client().post(f"/api/workspaces/{ws}/vaults", json.dumps({"name": "x"}),
                      content_type="application/json", **h)
    assert r.status_code == 403 and "read-only" in r.json()["detail"]


@pytest.mark.guard
def test_every_exclusion_names_a_real_route_family():
    """The list cannot rot: each entry still matches some route MCP serves (or the whole
    family has left MCP, in which case it is dropped from here)."""
    ops = api_tools._tool_operations()
    paths = {p.pattern for _m, p, _op in ops}

    def matches(predicate):
        for _m, pattern, _op in ops:
            # Turn the pattern back into a sample path: each parameter becomes "x".
            sample = re.sub(r"\[\^/\]\+", "x", pattern.pattern.strip("^$")).replace("\\", "")
            if predicate(sample):
                return True
        return False

    assert paths
    for prefix in act_as.EXCLUDED_PREFIXES:
        if prefix in ("/api/embed/", "/api/runner-sessions/"):
            continue  # not a tool family at all; listed so it can never become one quietly
        assert matches(lambda s, p=prefix: s.startswith(p)), prefix
    for pattern in act_as.EXCLUDED_PATTERNS:
        assert matches(lambda s, p=pattern: re.search(p, s) is not None), pattern


@pytest.mark.guard
def test_every_route_only_the_person_may_call_is_excluded():
    """A view that calls `_the_person_themself` refuses an act-as token, so a permission must
    never be asked for it: it would be refused after the person's passkey."""
    views = route_views()
    person_only, missing = set(), []
    for method, pattern, op in api_tools._tool_operations():
        if op in views and "_the_person_themself(" in inspect.getsource(inspect.unwrap(views[op])):
            path = re.sub(r"\[\^/\]\+", "x", pattern.pattern.strip("^$")).replace("\\", "")
            person_only.add(op)
            if act_as.excluded(path, method) is None:
                missing.append(f"{method} {path}")
    assert {"accept_local_app_changes", "delete_meeting", "open_listen_session"} <= person_only
    assert not missing, f"add these to act_as.PERSON_ONLY: {missing}"


@pytest.mark.guard
def test_every_learning_route_that_wants_a_person_or_an_admin_agent_is_excluded():
    """`brain.actor.of` refuses an act-as token whatever workspace is named, so a permission must never be asked for it."""
    views, seen, missing = route_views(), set(), []
    for method, pattern, op in api_tools._tool_operations():
        path = re.sub(r"\[\^/\]\+", "x", pattern.pattern.strip("^$")).replace("\\", "")
        if path.startswith("/api/brain/") and "actor_mod.of(request)" in inspect.getsource(inspect.unwrap(views[op])):
            seen.add(op)
            if act_as.excluded(path, method) is None:
                missing.append(f"{method} {path}")
    assert {"reread_run", "decide_knowledge_proposal"} <= seen
    assert not missing, f"add these to act_as.PERSON_ONLY: {missing}"
    # What learning found is still read as the person.
    for path in ("/api/brain/outputs/", "/api/brain/outputs/7", "/api/brain/knowledge/proposals", "/api/brain/autonomy"):
        assert act_as.excluded(path, "GET") is None, path


def test_what_only_the_person_may_do_is_refused_before_they_are_asked(w):
    for method, path in (("POST", "/api/local-apps/installations/7/accept"), ("DELETE", "/api/meetings/7"),
                         ("POST", "/api/w/dimagi/brain/knowledge/proposals/7"),
                         ("POST", "/api/w/dimagi/brain/runs/7/reread")):
        r = _ask(_login(w, _turn(w)), scope="write", bound_actions=[{"kind": "route", "method": method, "path": path}])
        assert r.status_code == 422 and "only the person may do this" in r.json()["detail"]
    assert not ActAsGrant.objects.exists()
    # Their neighbours at the same path stay reachable.
    assert act_as.excluded("/api/meetings/7", "GET") is None
    assert act_as.excluded("/api/local-apps/installations/7", "DELETE") is None


def test_a_route_mcp_does_not_serve_is_refused(w):
    token, _, _ = _live_token(w, "write")
    r = Client().post("/api/harness/runners/heartbeat", "{}", content_type="application/json",
                      **bearer_headers(token))
    assert r.status_code == 403


def test_the_token_cannot_mint_and_never_steps_up(w):
    token, _, _ = _live_token(w, "write")
    r = Client().post("/api/agents/hal/canopy-login", "{}", content_type="application/json",
                      **bearer_headers(token))
    assert r.status_code == 403


# --- MCP: the same line --------------------------------------------------------------------------


def test_mcp_lists_no_excluded_tool_and_a_read_grant_lists_no_write(w):
    token, _, _ = _live_token(w, "read")
    with _mcp_as(token):
        names = _tool_names()
    assert "get_agent" in names and "list_my_tasks" in names
    for gone in ("set_turn_mode", "list_tokens", "list_passkeys", "mint_agent_canopy_token",
                 "list_my_memory_collections", "site_call", "site_tools", "close_proposed_sessions"):
        assert gone not in names, gone


def test_mcp_refuses_writes_under_read_and_excluded_tools_under_write(w):
    read_token, _, _ = _live_token(w, "read")
    with _mcp_as(read_token), pytest.raises(ToolError, match="read-only"):
        async_to_sync(mcp.call_tool)("set_turn_mode", {"slug": "hal", "turn_mode": "auto"})
    write_token, grant, _ = _live_token(w, "write", turn=_turn(w, agent=w["eva"]))
    with _mcp_as(write_token), pytest.raises(ToolError, match="act-as-you permission"):
        async_to_sync(mcp.call_tool)("list_tokens", {})
    with _mcp_as(write_token):
        async_to_sync(mcp.call_tool)("set_turn_mode", {"slug": "hal", "turn_mode": "auto"})
    row = MCPAuditLog.objects.filter(tool="set_turn_mode", ok=True).get()
    assert (row.user, row.acting_agent, row.act_as_grant) == (w["jj"], "eva", str(grant.pk))
    assert row.turn_id == str(grant.turn_id)


def test_the_in_process_request_refuses_an_excluded_route_even_past_the_mcp_filter(w, monkeypatch):
    """Defence in depth: with the MCP filter out of the way, the route itself refuses."""
    from apps.mcp import act_as_scope

    monkeypatch.setattr(act_as_scope, "refusal", lambda tool, claims: None)
    token, _, _ = _live_token(w, "write")
    with _mcp_as(token), pytest.raises(ToolError, match="act-as-you permission"):
        async_to_sync(mcp.call_tool)("list_tokens", {})


def test_mcp_refuses_the_token_once_the_turn_ends(w):
    token, grant, _ = _live_token(w, "write")
    Turn.objects.filter(pk=grant.turn_id).update(status=Turn.DONE)
    assert async_to_sync(CanopyPATVerifier().verify_token)(token) is None


# --- attribution --------------------------------------------------------------------------------


def test_every_rest_request_is_a_call_log_row_naming_the_agent(w):
    token, grant, _ = _live_token(w, "write")
    answer = Client().get("/api/agents/hal/", **bearer_headers(token))
    row = MCPAuditLog.objects.get(tool="get_agent")
    assert (row.turn_id, row.request_id) == (str(grant.turn_id), answer["X-Request-Id"])
    assert (row.user, row.acting_agent, row.act_as_grant, row.ok) == (w["jj"], "hal", str(grant.pk), True)
    listed = _browser(w["jj"]).get("/api/events/mcp-calls").json()["items"]
    assert any(i["acting_agent"] == "hal" and i["user_email"] == JJ for i in listed)


def test_every_transition_is_an_admin_event_without_the_reason(w):
    token, grant, login = _live_token(w, "write")
    Client(**bearer_headers(login)).post(f"{REQUESTS}{grant.pk}/stop")
    kinds = list(Event.objects.filter(source="harness.act_as").values_list("kind", flat=True))
    assert set(kinds) == {"act_as.requested", "act_as.approved", "act_as.stopped"}
    approved = Event.objects.get(kind="act_as.approved")
    assert approved.payload["scope"] == "write" and approved.payload["person"] == JJ
    assert approved.payload["agent"] == "hal" and approved.payload["turn"] == str(grant.turn_id)
    for ev in Event.objects.filter(source="harness.act_as"):
        assert "stale tasks" not in json.dumps(ev.payload) + ev.summary


def test_the_sweep_records_expiry_once(w):
    _, grant, _ = _live_token(w, "read")
    ActAsGrant.objects.filter(pk=grant.pk).update(expires_at=timezone.now() - dt.timedelta(seconds=1))
    assert act_as.expire_due() == 1
    assert act_as.expire_due() == 0
    assert Event.objects.filter(kind="act_as.expired").count() == 1


def test_a_turn_the_token_starts_is_not_a_verified_askers(w):
    """So it can never chain into another act-as-you permission."""
    from apps.harness.caller_context import is_verified

    token, _, _ = _live_token(w, "write")
    payload = {"agent_slug": "hal", "origin": "api", "idempotency_key": uuid.uuid4().hex,
               "prompt": "and again", "ownership": "managed"}
    r = Client().post("/api/harness/turns/", json.dumps(payload), content_type="application/json",
                      **bearer_headers(token))
    assert r.status_code in (201, 403), r.content
    if r.status_code == 201:
        made = Turn.objects.get(pk=r.json()["id"])
        assert made.initiator_user == w["jj"] and not is_verified(made)


# --- a laptop: the turn finishes, the session (and the person's work in it) goes on ----------


def _laptop_session(w):
    from apps.canopy_sessions.models import RunnerBinding, Session

    laptop = Runner.objects.create(name="jj-mbp", kind=Runner.EMDASH, owner=w["jj"], workspace=w["ws"],
                                   last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], status=Session.ACTIVE)
    RunnerBinding.objects.create(session=session, runner=laptop, session_key="k1")
    turn = _turn(w, chat_session=session, status=Turn.DONE, claimed_by=laptop)
    login = turn_agent_tokens.issue_for_session(turn, laptop, session)["token"]
    return session, turn, login


def test_a_laptop_session_login_asks_and_its_token_lives_while_the_session_is_held(w):
    session, turn, login = _laptop_session(w)
    asked = _ask(login)
    assert asked.status_code == 201, asked.content
    gid = asked.json()["id"]
    assert _approve(w, gid, "read").status_code == 200
    token = _collect(login, gid).json()["token"]
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 200
    # The session closes: the permission is over.
    type(session).objects.filter(pk=session.pk).update(status="archived")
    r = Client().get("/api/me/attention/", **bearer_headers(token))
    assert r.status_code == 401


def test_a_laptop_session_permission_ends_when_someone_else_drives_the_session(w):
    session, turn, login = _laptop_session(w)
    gid = _ask(login).json()["id"]
    _approve(w, gid, "read")
    token = _collect(login, gid).json()["token"]
    _turn(w, by=w["col"], chat_session=session, status=Turn.DONE)  # a colleague's message
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 401


# --- a chat: the link reaches the person only when the asking turn ends -----------------------


def _chat(w):
    from apps.canopy_sessions.models import Session

    return Session.objects.create(workspace=w["ws"], agent=w["hal"], status=Session.ACTIVE)


def _chat_turn(w, session, *, by=None, status=Turn.RUNNING):
    return _turn(w, chat_session=session, by=by, status=status)


def test_a_request_waits_four_hours_and_the_permission_stays_thirty_minutes(w):
    gid = _ask(_login(w, _turn(w))).json()["id"]
    grant = ActAsGrant.objects.get(pk=gid)
    waits = grant.request_expires_at - grant.created_at
    assert dt.timedelta(hours=3, minutes=59) < waits <= dt.timedelta(hours=4)
    approval = ApprovalRequest.objects.get(idempotency_key=f"agent.act_as:{grant.pk}")
    assert approval.expires_at - approval.created_at > dt.timedelta(hours=3, minutes=59)
    assert act_as.LIFETIME == dt.timedelta(minutes=30)


def test_in_a_chat_the_request_outlives_the_turn_and_a_later_turn_collects_it_once(w):
    session = _chat(w)
    first = _chat_turn(w, session)
    first_login = _login(w, first)
    gid = _ask(first_login, scope="read").json()["id"]
    # The turn ends, and only now does its reply (with the link) reach Jonathan.
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    assert _status(first_login, gid).json()["status"] == "pending"
    assert _approve(w, gid, "read").status_code == 200
    # He answers in the chat: a new turn, with a new login, picks it up.
    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    second = _chat_turn(w, session)
    second_login = _login(w, second)
    got = _status(second_login, gid).json()
    assert got["status"] == "approved" and got["token_ready"] is True
    token = _collect(second_login, gid).json()["token"]
    assert _collect(second_login, gid).status_code == 409
    assert _collect(first_login, gid).status_code == 409  # once, whoever collects it
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 200
    # The asking turn has long ended; the conversation is what keeps it.
    Turn.objects.filter(pk=second.pk).update(status=Turn.DONE)
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 200


def test_in_a_chat_the_permission_ends_when_someone_else_speaks_or_the_chat_closes(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    login = _login(w, turn)
    gid = _ask(login, scope="read").json()["id"]
    _approve(w, gid, "read")
    token = _collect(login, gid).json()["token"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 200
    type(session).objects.filter(pk=session.pk).update(status="archived")
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 401


def test_in_a_chat_a_colleagues_message_ends_a_waiting_request(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    login = _login(w, turn)
    gid = _ask(login).json()["id"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    _chat_turn(w, session, by=w["col"], status=Turn.DONE)
    assert _status(login, gid).json()["status"] == "expired"


def _notice(w, session, *, accountable=None):
    """A turn canopy itself queues in a chat, as `child_signals` does when a session this chat started asks,
    answers or goes idle."""
    turn = _chat_turn(w, session, status=Turn.DONE)
    Turn.objects.filter(pk=turn.pk).update(initiator_kind="system", initiator_via="child_idle",
                                           initiator_user=accountable or w["jj"])
    return turn


def test_in_a_chat_canopys_own_notices_do_not_end_the_permission(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    login = _login(w, turn)
    gid = _ask(login, scope="read").json()["id"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    _notice(w, session)
    assert _status(login, gid).json()["status"] == "pending"
    _approve(w, gid, "read")
    token = _collect(login, gid).json()["token"]
    _notice(w, session)
    _notice(w, session)
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 200


def test_the_news_the_permission_outlives_is_every_kind_canopy_sends():
    from apps.canopy_sessions import child_failed, child_signals, lineage_api

    assert set(turn_asker.CHILD_NEWS_VIAS) == {
        child_signals.VIA_ASKED, child_signals.VIA_ANSWERED, child_signals.VIA_IDLE, child_failed.VIA,
        lineage_api.REPORT_VIA, lineage_api.RELAY_VIA}


def test_a_scheduled_turn_in_the_chat_still_ends_the_permission(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    login = _login(w, turn)
    gid = _ask(login, scope="read").json()["id"]
    _approve(w, gid, "read")
    token = _collect(login, gid).json()["token"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    scheduled = _notice(w, session)
    Turn.objects.filter(pk=scheduled.pk).update(initiator_via="schedule")
    assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 401


def test_a_notice_does_not_hide_that_someone_else_or_an_agent_spoke_last(w):
    for who_spoke in ("colleague", "agent"):
        session = _chat(w)
        turn = _chat_turn(w, session)
        login = _login(w, turn)
        gid = _ask(login, scope="read").json()["id"]
        _approve(w, gid, "read")
        token = _collect(login, gid).json()["token"]
        Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
        other = _chat_turn(w, session, by=w["col"], status=Turn.DONE)
        if who_spoke == "agent":
            Turn.objects.filter(pk=other.pk).update(initiator_kind="agent", initiator_user=w["eva"].user)
        _notice(w, session)
        assert Client().get("/api/me/attention/", **bearer_headers(token)).status_code == 401, who_spoke


def test_a_turn_outside_the_chat_or_another_agent_cannot_collect_it(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    gid = _ask(_login(w, turn)).json()["id"]
    _approve(w, gid, "read")
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    elsewhere = _login(w, _turn(w))  # hal, Jonathan, but not in this chat
    assert _status(elsewhere, gid).status_code == 404
    eva = _login(w, _turn(w, agent=w["eva"]))
    assert _status(eva, gid).status_code == 404


def test_a_later_turn_in_the_chat_may_stop_it(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    gid = _ask(_login(w, turn)).json()["id"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    later = _login(w, _chat_turn(w, session))
    assert Client(**bearer_headers(later)).post(f"{REQUESTS}{gid}/stop").json()["status"] == "stopped"


def test_one_request_waits_per_chat(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    assert _ask(_login(w, turn)).status_code == 201
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    assert _ask(_login(w, _chat_turn(w, session))).status_code == 409


def test_the_agent_lists_its_requests_in_this_chat_without_tokens(w):
    session = _chat(w)
    turn = _chat_turn(w, session)
    gid = _ask(_login(w, turn), scope="read").json()["id"]
    _approve(w, gid, "read")
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    later = _login(w, _chat_turn(w, session))
    listed = Client().get(REQUESTS, **bearer_headers(later)).json()
    assert [r["id"] for r in listed] == [gid] and "token" not in listed[0]
    other = _login(w, _turn(w, agent=w["eva"]))
    assert Client().get(REQUESTS, **bearer_headers(other)).json() == []
    # The token is still uncollected: the later turn collects it.
    assert _collect(later, gid).json()["token"]


def test_the_push_is_recorded_as_the_approvals_delivery(w, monkeypatch, django_capture_on_commit_callbacks):
    monkeypatch.setattr("apps.approvals.channel_push.send_to_user", lambda user, **kw: 2)
    with django_capture_on_commit_callbacks(execute=True):
        gid = _ask(_login(w, _turn(w))).json()["id"]
    approval = _approval(gid)
    assert ApprovalDelivery.objects.filter(request=approval, user=w["jj"], channel="push").exists()


def test_an_unreviewed_turn_may_act_as_you_to_read_only(w):
    # `auto` is a turn nobody reviews: write authority as the person would have no human in it.
    login = _login(w, _turn(w, turn_mode="auto"))
    for scope in ("write", "either"):
        r = _ask(login, scope=scope)
        assert r.status_code == 403 and "unreviewed" in r.json()["detail"], scope
    assert _ask(login, scope="read").status_code in (200, 201)


def test_a_reviewed_turn_may_still_ask_for_write(w):
    assert _ask(_login(w, _turn(w, turn_mode="manual")), scope="write").status_code in (200, 201)


# --- an auto chat the person is attending may ask for write ----------------------------------


def _attended(w, **kw):
    """An auto turn typed by Jonathan in a canopy-web chat he is present in."""
    from apps.canopy_sessions import presence

    session = _chat(w)
    presence.touch(session.id, w["jj"].pk)
    return _turn(w, chat_session=session, turn_mode="auto", **kw)


def test_an_attended_auto_chat_may_ask_for_write_and_the_passkey_approval_is_the_review(w):
    turn = _attended(w)
    login = _login(w, turn)
    asked = _ask(login, scope="either")
    assert asked.status_code == 201, asked.content
    gid = asked.json()["id"]
    # Still nothing without the person's passkey touch, and only the same person approves.
    assert _status(login, gid).json().get("token") in (None, "")
    assert _begin(_browser(w["col"]), gid).status_code == 404
    assert _approve(w, gid, "write").status_code == 200
    assert ActAsGrant.objects.get(pk=gid).scope == "write"
    assert _collect(login, gid).json()["token"].startswith(act_as.PREFIX)


def test_an_attended_auto_chat_approval_survives_the_person_leaving_the_chat_tab(w):
    from apps.canopy_sessions import presence

    turn = _attended(w)
    gid = _ask(_login(w, turn), scope="write").json()["id"]
    presence.leave(turn.chat_session_id, w["jj"].pk)  # they went to the approval page
    assert _approve(w, gid, "write").status_code == 200


@pytest.mark.parametrize("change", [
    {"initiator_kind": "system", "initiator_assurance": "internal", "initiator_via": "schedule"},
    {"initiator_kind": "agent", "initiator_assurance": "internal", "initiator_via": "agent"},
    {"origin": Turn.ORIGIN_EMAIL},
    {"origin": Turn.ORIGIN_API},
    {"origin": Turn.ORIGIN_CANOPY_SCHEDULER},
    {"capability": "ask"},
])
def test_auto_turns_nobody_attends_stay_read_only(w, change):
    from apps.canopy_sessions import presence

    session = _chat(w)
    presence.touch(session.id, w["jj"].pk)
    turn = _turn(w, chat_session=session, turn_mode="auto")
    login = _login(w, turn)  # issued first: a confined turn is never given one
    Turn.objects.filter(pk=turn.pk).update(**change)
    r = _ask(login, scope="write")
    assert r.status_code == 403, (change, r.content)


def test_an_auto_chat_with_the_person_absent_stays_read_only(w):
    from apps.canopy_sessions import presence

    turn = _attended(w)
    presence.leave(turn.chat_session_id, w["jj"].pk)
    r = _ask(_login(w, turn), scope="write")
    assert r.status_code == 403 and "unreviewed" in r.json()["detail"]
    assert _ask(_login(w, turn), scope="read").status_code == 201


def test_an_auto_chat_present_for_someone_else_stays_read_only(w):
    """Present means the asker, not any member of the chat."""
    from apps.canopy_sessions import presence

    session = _chat(w)
    presence.touch(session.id, w["col"].pk)
    turn = _turn(w, chat_session=session, turn_mode="auto")
    assert _ask(_login(w, turn), scope="write").status_code == 403


def test_an_unattended_auto_grant_cannot_be_approved_as_write_either(w):
    """A read request raised to write is refused as before; and a write request from a
    non-chat auto turn never exists to approve."""
    login = _login(w, _turn(w, turn_mode="auto"))
    assert _ask(login, scope="write").status_code == 403


# --- a chat with no agent asks too, with its caller token (`act_as._chat_ask`) --------------


@pytest.fixture
def attending(monkeypatch):
    """The person is in the chat now (`presence.is_present`)."""
    from apps.canopy_sessions import presence

    monkeypatch.setattr(presence, "is_present", lambda session_id, user_id: True)


def _agentless_chat(w, *, by=None, **turn_kw):
    """A project chat with no agent, and the person's current message in it."""
    session = Session.objects.create(workspace=w["ws"], project="canopy-web", created_by=w["jj"],
                                     title="repo chat")
    turn_kw.setdefault("status", Turn.RUNNING)
    turn = Turn.objects.create(
        agent=None, chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="publish my drafts",
        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_via="chat",
        initiator_assurance="session", initiator_user=by or w["jj"], claimed_by=w["box"], **turn_kw)
    return session, turn, caller_tokens.mint(turn, scoped=True)


def _chat_ask(token, scope="write", reason="Publish my two project-files drafts"):
    return Client().post(REQUESTS, json.dumps({"reason": reason, "scope": scope}),
                         content_type="application/json", **bearer_headers(token))


def test_an_agentless_chat_asks_and_the_grant_names_no_agent(w, attending):
    session, turn, token = _agentless_chat(w)
    asked = _chat_ask(token)
    assert asked.status_code == 201, asked.content
    grant = ActAsGrant.objects.get(pk=asked.json()["id"])
    assert grant.agent is None and grant.person == w["jj"] and grant.login_session_id == session.pk
    assert act_as.attribution(grant) == f"chat as {w['jj'].email}"
    status = Client().get(f"{REQUESTS}{grant.pk}", **bearer_headers(token)).json()
    assert status["agent"] == "chat" and status["token"] is None  # nothing until the passkey approval


def test_the_passkey_approval_gives_that_chat_a_token_once(w, attending):
    _, _, token = _agentless_chat(w)
    gid = _chat_ask(token).json()["id"]
    assert _approve(w, gid, "write").status_code == 200
    first = _collect(token, gid).json()
    assert first["status"] == ActAsGrant.APPROVED and first["token"].startswith(act_as.PREFIX)
    assert _collect(token, gid).status_code == 409
    raw = first["token"]
    me = Client().get("/api/me/", **bearer_headers(raw))
    assert me.status_code == 200 and me.json()["email"] == w["jj"].email
    assert Client().get("/api/tokens/", **bearer_headers(raw)).status_code == 403  # still excluded


def test_every_rest_request_of_a_chat_with_no_agent_is_a_call_log_row(w, attending):
    _, _, token = _agentless_chat(w)
    gid = _chat_ask(token).json()["id"]
    _approve(w, gid, "write")
    raw = _collect(token, gid).json()["token"]
    Client().get("/api/me/", **bearer_headers(raw))
    row = MCPAuditLog.objects.get(act_as_grant=gid)
    assert (row.user, row.acting_agent, row.ok) == (w["jj"], "chat", True)


def test_a_person_who_is_not_present_is_not_asked(w):
    _, _, token = _agentless_chat(w)
    asked = _chat_ask(token)
    assert asked.status_code == 403 and "present" in asked.json()["detail"]


def test_a_finished_turn_or_an_agents_chat_asks_no_one(w, attending):
    _, _, token = _agentless_chat(w, status=Turn.DONE, finished_at=timezone.now())
    assert _chat_ask(token).status_code in (401, 403)
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"], title="hal chat")
    turn = Turn.objects.create(
        agent=None, chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="x",
        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_via="chat",
        initiator_assurance="session", initiator_user=w["jj"], claimed_by=w["box"], status=Turn.RUNNING)
    with pytest.raises(act_as.Refused) as exc:
        act_as._chat_turn(w["jj"], {"type": "caller_token", "id": 1, "turn_id": str(turn.pk)})
    assert "agent's turn asks with the login" in str(exc.value)


def test_another_conversations_caller_token_neither_reads_nor_stops_it(w, attending):
    _, _, token = _agentless_chat(w)
    gid = _chat_ask(token).json()["id"]
    _, _, other = _agentless_chat(w)
    assert Client().get(f"{REQUESTS}{gid}", **bearer_headers(other)).status_code == 404
    assert Client().post(f"{REQUESTS}{gid}/stop", **bearer_headers(other)).status_code == 404
    stopped = Client().post(f"{REQUESTS}{gid}/stop", **bearer_headers(token))
    assert stopped.status_code == 200 and stopped.json()["status"] == ActAsGrant.STOPPED


def test_the_approval_card_says_it_is_a_chat_with_no_agent(w, attending):
    from apps.approvals.models import ApprovalRequest

    _, _, token = _agentless_chat(w)
    gid = _chat_ask(token).json()["id"]
    card = ApprovalRequest.objects.get(idempotency_key=f"agent.act_as:{gid}")
    assert "this canopy chat (no agent)" in card.title and card.workspace_id == w["ws"].pk


def test_a_missing_last_slash_is_named_in_the_refusal(w):
    token, _, _ = _live_token(w, "read")
    r = Client().get("/api/agents", **bearer_headers(token))
    assert r.status_code == 403 and "Did you mean GET /api/agents/?" in r.json()["detail"]
    r = Client().get("/api/tokens", **bearer_headers(token))
    assert "Did you mean" not in r.json()["detail"], "a route it may not reach is not offered"
