"""A BOUND act-as-you permission: one asked for named actions, shown as exactly those on the
passkey page, that can do those and nothing else (`apps/harness/act_as.py` § bound grants).

The rules this file pins:

* a general permission is unchanged: it still never reaches an agent's credentials;
* `agent_credentials_add` adds NEW keys it names to the asking agent's OWN vault, over REST
  (flat and tenant URL) and MCP — never a key it does not name, never one already set (checked
  before the route and again under the write's lock), never another agent's vault, never read;
* a bound permission reaches nothing else: no other exclusion, no ordinary read or write;
* a `route` action is one exact route and unlocks no exclusion;
* bad bound actions are refused when asked (422, saying what is wrong);
* the approval page says exactly what it may do; values appear in no record.
"""
from __future__ import annotations

import json
import logging
import re

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client
from django.utils import timezone
from fastmcp.exceptions import ToolError

from apps.agents.models import Agent, AgentCredential
from apps.agents.services import set_agent_credentials
from apps.contacts import services as contact_services
from apps.contacts.models import PersonFact
from apps.events.models import Event
from apps.approvals.models import ApprovalRequest
from apps.api import nearest
from apps.harness import act_as
from apps.harness.models import ActAsGrant, Runner, RunnerAssignment, Turn
from apps.mcp import api_tools
from apps.mcp.models import MCPAuditLog
from apps.mcp.server import mcp
from apps.passkeys.testing import give_vault_key
from apps.slack.models import SlackChannelIngest, SlackInstallation
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_workspace
from tests.fixtures.built_once import built_once
from tests.fixtures.passkey_confirm import give_passkey
from tests.token_helpers import bearer_headers
from tests.fixtures.accounts import logged_in as _browser
from tests.fixtures.mcp_calls import as_token as _mcp_as, tool_names as _tool_names
from tests.fixtures.route_inputs import no_network, sample_input
from tests.fixtures.route_reach import asks_for_a_workspace, refuses_itself
from tests.fixtures.route_views import route_views
from tests.fixtures.turns import asked_turn, box_login as _login

pytestmark = pytest.mark.django_db

REQUESTS = "/api/me/act-as-requests/"
JJ = "jj@dimagi.com"
ONE = "3f0c1a2e-0000-4000-8000-000000000001"

# The ask → passkey approve → collect helpers, as in `tests/test_act_as_you_on_canopy.py`.


def _turn(w, *, agent=None, **kw):
    kw.setdefault("status", Turn.RUNNING)
    kw.setdefault("claimed_by", w["box"])
    return asked_turn(w["jj"], agent=agent or w["hal"], prompt="store my account", **kw)


def _ask(login: str, scope="either", reason="Move my three stale tasks to Done", **extra):
    return Client().post(REQUESTS, json.dumps({"reason": reason, "scope": scope, **extra}),
                         content_type="application/json", **bearer_headers(login))


def _status(login: str, grant_id):
    return Client().get(f"{REQUESTS}{grant_id}", **bearer_headers(login))


def _collect(login: str, grant_id):
    return Client().post(f"{REQUESTS}{grant_id}/collect", **bearer_headers(login))


def _approval(grant_id) -> ApprovalRequest:
    return ApprovalRequest.objects.get(idempotency_key=f"agent.act_as:{grant_id}")


def _approve(w, grant_id, scope="write"):
    """The person's browser on the request's approval page: begin, sign with the passkey, finish."""
    browser = _browser(w["jj"])
    approval = _approval(grant_id).pk
    started = browser.post(f"/api/approvals/{approval}/approve/begin")
    assert started.status_code == 200, started.content
    return browser.post(f"/api/approvals/{approval}/approve/finish",
                        json.dumps({"credential": w["passkey"].get(started.json()["options"]), "choice": scope}),
                        content_type="application/json")


def _live_token(w, scope="write"):
    """A GENERAL grant: ask, approve, collect: (token, grant, login)."""
    login = _login(w, _turn(w))
    asked = _ask(login, scope="either" if scope != "read" else "read")
    assert asked.status_code == 201, asked.content
    gid = asked.json()["id"]
    assert _approve(w, gid, scope).status_code == 200
    return _collect(login, gid).json()["token"], ActAsGrant.objects.get(pk=gid), login


KEYS = ["IHME_GBD_EMAIL", "IHME_GBD_PASSWORD"]
SECRET = "s3cret-value-never-logged-9f8e7d"
ADD = {"kind": "agent_credentials_add", "agent": "hal", "keys": KEYS}


@built_once
def w():
    """The same world as `tests/test_act_as_you_on_canopy.py::w`: Jonathan owns the workspace,
    Hal and Eva are agents on his box, and he has a passkey."""
    ws = a_workspace()
    jj = User.objects.create_user("jj", JJ, "pw")
    wsvc.ensure_member(ws, jj, M.OWNER)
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
    return {"ws": ws, "jj": jj, "hal": hal, "eva": eva, "box": box, "passkey": give_passkey(jj)}


@built_once
def vault(w):
    give_vault_key(w["jj"])  # someone to seal a value to: every agent vault write is zero-knowledge
    return w


def _bound_token(w, actions, scope="either", *, turn=None, with_login=False):
    """Ask bound to `actions`, approve with the passkey, collect: (token, grant[, login])."""
    login = _login(w, turn or _turn(w))
    asked = _ask(login, scope=scope, reason="Store the IHME account I just made", bound_actions=actions)
    assert asked.status_code == 201, asked.content
    gid = asked.json()["id"]
    grant = ActAsGrant.objects.get(pk=gid)
    assert _approve(w, gid, grant.requested_scope).status_code == 200
    token = _collect(login, gid).json()["token"]
    assert token and token.startswith(act_as.PREFIX)
    grant = ActAsGrant.objects.get(pk=gid)
    return (token, grant, login) if with_login else (token, grant)


def _put(token, values, slug="hal", prefix="/api"):
    return Client().put(f"{prefix}/agents/{slug}/credentials", json.dumps({"values": values}),
                        content_type="application/json", **bearer_headers(token))


# --- a general permission is unchanged ----------------------------------------------------------


def test_a_general_write_grant_still_never_reaches_an_agents_credentials(vault):
    token, grant, _ = _live_token(vault, "write")
    assert grant.bound_actions == []
    r = _put(token, {"IHME_GBD_EMAIL": SECRET})
    assert r.status_code == 403 and "an agent's vault, credentials and keys" in r.json()["detail"]
    assert not AgentCredential.objects.exists()


def test_a_general_request_reads_back_no_bound_actions(w):
    r = _ask(_login(w, _turn(w)))
    assert r.status_code == 201 and r.json()["bound_actions"] == [] and r.json()["bound_summary"] == ""


# --- asking --------------------------------------------------------------------------------------


def test_a_bound_ask_is_stored_normalized_and_needs_write(w):
    r = _ask(_login(w, _turn(w)), scope="either", reason="x",
             bound_actions=[{**ADD, "keys": list(reversed(KEYS))}])
    assert r.status_code == 201, r.content
    body = r.json()
    assert body["bound_actions"] == [ADD]
    assert body["bound_summary"] == ("add new credentials IHME_GBD_EMAIL, IHME_GBD_PASSWORD to hal's vault "
                                     "(cannot change existing ones)")
    grant = ActAsGrant.objects.get(pk=body["id"])
    assert (grant.bound_actions, grant.requested_scope) == ([ADD], "write")


@pytest.mark.parametrize("action,says", [
    ({"kind": "vault_everything", "agent": "hal"}, "kind"),
    ({**ADD, "agent": "eva"}, "OWN vault"),
    ({**ADD, "keys": ["ihme-email"]}, "environment variable"),
    ({**ADD, "keys": []}, "keys"),
    ({**ADD, "keys": ["A", "A"]}, "twice"),
    ({**ADD, "values": {"A": "x"}}, ""),
    ({"kind": "route", "method": "GET", "path": "/api/tokens/"}, "never reaches"),
    ({"kind": "route", "method": "PUT", "path": "/api/agents/hal/credentials"}, "never reaches"),
    ({"kind": "route", "method": "PUT", "path": "/api/agents/hal/vault/zk/values"}, "never reaches"),
    ({"kind": "route", "method": "PUT", "path": "/api/agents/*/turn-mode"}, "exact"),
    ({"kind": "route", "method": "PATCH", "path": "/api/agents/../tokens"}, "exact"),
    ({"kind": "route", "method": "POST", "path": "/api/harness/runners/heartbeat"}, "serves as a tool"),
])
def test_a_bad_bound_action_is_refused_when_asked(w, action, says):
    r = _ask(_login(w, _turn(w)), scope="write", bound_actions=[action])
    assert r.status_code == 422, (action, r.status_code, r.content)
    assert says in json.dumps(r.json()), r.json()
    assert not ActAsGrant.objects.exists()


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/canopy-sessions/"), ("GET", "/api/canopy-sessions/search"), ("GET", "/api/agents"),
    ("GET", "/api/ddd/runs/r1/"), ("POST", "/api/tasks/"),
    # One thing by its id, looked up among the lists.
    ("GET", "/api/vault-waits/7"), ("GET", "/api/checkins/runs/7"),
    ("GET", "/api/brain/outputs/7"), ("GET", f"/api/slack-ingests/{ONE}"), ("POST", f"/api/slack-ingests/{ONE}/revoke"),
    ("POST", f"/api/canopy-sessions/{ONE}/settle"), ("POST", "/api/local-apps/submissions/"),
    # One thing that means nothing outside a workspace: the route's own helper refuses without one.
    ("GET", "/api/people/7/"), ("GET", "/api/people/7/projects/"), ("GET", "/api/people/7/addresses/"),
    ("GET", "/api/people/7"), ("POST", "/api/people/7/facts/"),
    # An id that is not written in plain digits, which the route still reads as a number.
    ("GET", "/api/people/1.0/"), ("GET", "/api/people/-1/"), ("GET", "/api/people/1_0/projects/"),
    ("GET", "/api/vault-waits/1.0"),
    # A name two workspaces may both use.
    ("GET", "/api/recipes/weekly/"), ("PATCH", "/api/recipes/weekly/"), ("DELETE", "/api/recipes/weekly/"),
    ("POST", "/api/recipes/weekly/versions"), ("GET", "/api/recipes/weekly/runs/"), ("POST", "/api/recipes/weekly/runs/")])
def test_a_bound_list_or_create_names_its_workspace_before_anyone_is_asked(w, method, path):
    """Naming none, it would be refused for a person in two organisations, once they had approved."""
    login = _login(w, _turn(w))
    r = _ask(login, scope="either", bound_actions=[{"kind": "route", "method": method, "path": path}])
    named = f"/api/w/<workspace>{path.removeprefix('/api')}"
    assert r.status_code == 422 and named in r.json()["detail"], r.content
    assert not ActAsGrant.objects.exists()
    r = _ask(login, scope="either",
             bound_actions=[{"kind": "route", "method": method, "path": named.replace("<workspace>", w["ws"].slug)}])
    assert r.status_code == 201, r.content


@pytest.mark.parametrize("path", ["/api/me/", "/api/agents/hal/", f"/api/canopy-sessions/{ONE}",
                                  "/api/workspaces/", "/api/vault-grants/mine", "/api/vault-waits/mine",
                                  "/api/local-apps/submissions/", "/api/recipes/runs/r1/"])
def test_a_bound_read_of_one_thing_or_of_the_person_needs_no_workspace(w, path):
    r = _ask(_login(w, _turn(w)), scope="read", bound_actions=[{"kind": "route", "method": "GET", "path": path}])
    assert r.status_code == 201, r.content


def _get(path):
    return {"kind": "route", "method": "GET", "path": path}


@pytest.fixture
def person(w):
    """The person's own id, once they are in a second organisation."""
    wsvc.ensure_member(a_workspace("elsewhere"), w["jj"], M.OWNER)
    return contact_services.person_for(user=w["jj"]).pk


def test_a_bound_route_is_shown_everywhere_with_the_workspace_it_names(w, person):
    path = f"/api/w/dimagi/people/{person}/projects/"
    login = _login(w, _turn(w))
    asked = _ask(login, scope="read", bound_actions=[_get(path)]).json()
    page = _browser(w["jj"]).get(f"/api/approvals/{_approval(asked['id']).pk}").json()
    for said in (asked, _status(login, asked["id"]).json()):
        assert said["bound_actions"] == [_get(path)] and said["bound_summary"] == f"GET {path}"
    assert f"GET {path}" in page["summary"] and f"Only this: GET {path}" in page["plan"]
    # The address shown is one that works, slash and all, however it was asked.
    r = _ask(_login(w, _turn(w)), scope="read", bound_actions=[_get(path.rstrip("/"))])
    assert r.json()["bound_summary"] == f"GET {path}"


def test_a_bound_route_answers_in_its_workspace_named_or_not_and_in_no_other(w, person):
    path = f"/people/{person}/projects/"
    token, _grant = _bound_token(w, [_get(f"/api/w/dimagi{path}")], scope="read")
    h = bearer_headers(token)
    for ok in (f"/api/w/dimagi{path}", f"/api{path}", f"/api{path}?workspace=dimagi",
               f"/api/w/dimagi{path}?workspace=dimagi"):
        r = Client().get(ok, **h)
        assert r.status_code == 200 and r.json()["workspace"] == "dimagi", (ok, r.content)
    for other in (f"/api/w/elsewhere{path}", f"/api{path}?workspace=elsewhere",
                  f"/api/w/dimagi{path}?workspace=elsewhere", f"/api{path}?workspace=dimagi&workspace=elsewhere"):
        r = Client().get(other, **h)
        assert r.status_code == 403 and f"GET /api/w/dimagi{path}" in r.json()["detail"], (other, r.content)


def test_a_bound_write_lands_in_its_workspace_whatever_its_body_names(w, person):
    path = f"/people/{person}/facts/"
    token, _grant = _bound_token(w, [{"kind": "route", "method": "POST", "path": f"/api/w/dimagi{path}"}])

    def post(at, **body):
        return Client().post(at, json.dumps({"kind": "preference", "statement": "Prefers short mail", **body}), content_type="application/json",
                             **bearer_headers(token))

    for at in (f"/api/w/dimagi{path}", f"/api{path}"):
        r = post(at, workspace="elsewhere")
        assert r.status_code == 403 and "elsewhere" in r.json()["detail"], r.content
    assert not PersonFact.objects.exists()
    for body in ({}, {"workspace": "dimagi"}):
        r = post(f"/api{path}", **body)
        assert r.status_code == 201, r.content
    assert set(PersonFact.objects.values_list("workspace", flat=True)) == {"dimagi"}


def test_a_body_may_still_name_a_workspace_that_is_not_where_the_call_is_made():
    """Moving an agent names where it goes, not where the call is."""
    path = "/api/w/dimagi/agents/hal/move"
    bound = act_as.normalize_bound([{"kind": "route", "method": "POST", "path": path}], agent=None)
    assert act_as.bound_refusal(bound, "POST", path, "write",
                                body=b'{"workspace": "elsewhere"}') is None


def test_one_route_bound_in_two_workspaces_must_be_called_in_one_of_them(w, person):
    path = f"/people/{person}/projects/"
    token, _grant = _bound_token(w, [_get(f"/api/w/{ws}{path}") for ws in ("dimagi", "elsewhere")], scope="read")
    h = bearer_headers(token)
    for ws in ("dimagi", "elsewhere"):
        for at in (f"/api/w/{ws}{path}", f"/api{path}?workspace={ws}"):
            assert Client().get(at, **h).json()["workspace"] == ws
    r = Client().get(f"/api{path}", **h)
    assert r.status_code == 403
    assert all(f"/api/w/{ws}{path}" in r.json()["detail"] for ws in ("dimagi", "elsewhere"))


def test_a_permission_approved_before_routes_kept_their_workspace_still_works(w, person):
    path = f"/people/{person}/projects/"
    token, grant = _bound_token(w, [_get(f"/api/w/dimagi{path}")], scope="read")
    ActAsGrant.objects.filter(pk=grant.pk).update(bound_actions=[_get(f"/api{path}".rstrip("/"))])
    for ws in ("dimagi", "elsewhere"):
        r = Client().get(f"/api/w/{ws}{path}", **bearer_headers(token))
        assert r.status_code == 200 and r.json()["workspace"] == ws, r.content
    assert Client().get(f"/api{path}", **bearer_headers(token)).status_code == 400


def test_a_bound_route_works_the_same_over_mcp(w, person):
    path = f"/api/w/dimagi/people/{person}/projects/"
    token, _grant = _bound_token(w, [_get(path)], scope="read")
    with _mcp_as(token):
        assert "list_person_projects" in _tool_names() and "get_person" not in _tool_names()
        for named in ({}, {"workspace": "dimagi"}):
            async_to_sync(mcp.call_tool)("list_person_projects", {"person_id": person, **named})
        with pytest.raises(ToolError, match=re.escape(path)):
            async_to_sync(mcp.call_tool)("list_person_projects", {"person_id": person, "workspace": "elsewhere"})


def test_an_address_naming_two_workspaces_is_refused_when_asked(w):
    r = _ask(_login(w, _turn(w)), scope="read", bound_actions=[_get("/api/w/dimagi/w/elsewhere/people/7/")])
    assert r.status_code == 422 and "one workspace" in r.json()["detail"], r.content
    assert not ActAsGrant.objects.exists()


def test_an_address_naming_two_workspaces_asked_for_before_that_was_refused_does_nothing(w, person):
    """It was stored without the first one, and no call could use it: `/api/w/<second>/…` is what it reads as now."""
    path = f"/people/{person}/projects/"
    token, grant = _bound_token(w, [_get(f"/api/w/dimagi{path}")], scope="read")
    for ws in ("elsewhere", "dimagi"):
        ActAsGrant.objects.filter(pk=grant.pk).update(bound_actions=[_get(f"/api/w/{ws}{path}".rstrip("/"))])
        for at in (f"/api{path}", f"/api/w/dimagi{path}", f"/api/w/elsewhere{path}", f"/api{path}?workspace={ws}",
                   f"/api/w/dimagi/w/elsewhere{path}"):
            r = Client().get(at, **bearer_headers(token))
            assert r.status_code == 403, (ws, at, r.content)


@pytest.mark.parametrize("asked", ["/api/w/dimagi/dynamic-views/guide/", "/api/w/dimagi/dynamic-views/guide"])
def test_a_route_beside_one_that_takes_an_id_is_shown_at_the_address_that_works(w, asked):
    token, grant = _bound_token(w, [_get(asked)], scope="read")
    shown = act_as.shown_actions(grant.bound_actions)[0]["path"]
    assert shown == "/api/w/dimagi/dynamic-views/guide/"
    assert Client().get(shown, **bearer_headers(token)).status_code == 200


@pytest.mark.guard
def test_every_route_is_shown_at_the_address_it_answers():
    views, seen, wrong = route_views(), 0, {}
    for template, item in api_tools.tool_spec(api_tools.api_schema())["paths"].items():
        ids = {p["name"]: {"integer": "1"}.get(p["schema"].get("type"), ONE) for op in item.values()
               for p in (*item.get("parameters", ()), *op.get("parameters", ())) if p["in"] == "path"}
        path = f"/api/w/dimagi{template.format(**ids).removeprefix('/api')}"
        for method, op in item.items():
            for asked in {path, path.rstrip("/"), f"{path.rstrip('/')}/"}:
                try:
                    kept = act_as._normalize_route({"kind": "route", "method": method, "path": asked})["path"]
                except act_as.Refused:
                    continue
                seen += 1
                if kept != path or nearest.view_at(method, act_as.flat_path(kept)) is not views[op["operationId"]]:
                    wrong[f"{method} {asked}"] = kept
    assert seen > 1500 and not wrong, wrong


def test_an_address_ending_in_a_newline_is_refused_when_asked(w):
    """No call has such an address, so its approval could never be used."""
    login = _login(w, _turn(w))
    for path in ("/api/me/\n", "/api/people/7/\n"):
        r = _ask(login, scope="read", bound_actions=[{"kind": "route", "method": "GET", "path": path}])
        assert r.status_code == 422 and "one exact canopy API path" in r.json()["detail"], r.content
    assert not ActAsGrant.objects.exists()


def _bindable(w):
    """Every call an agent may bind that `spans_workspaces` lets through: (method, template, an address of it, its view)."""
    views = route_views()
    ids = {"integer": "1", "uuid": "00000000-0000-4000-8000-000000000001"}
    for template, item in api_tools.tool_spec(api_tools.api_schema())["paths"].items():
        for method, op in item.items():
            if method.upper() not in act_as._METHODS:
                continue
            path = template
            for p in (*item.get("parameters", ()), *op.get("parameters", ())):
                if p["in"] == "path":
                    kind = p["schema"]
                    path = path.replace(f"{{{p['name']}}}", ids.get(kind.get("format")) or ids.get(kind.get("type")) or "x")
            assert "{" not in path, template
            flat = path.rstrip("/")
            if act_as.excluded(flat, method.upper()) or act_as.never_as_someone(method, path):
                continue  # refused at the ask, whatever it names
            if not act_as.spans_workspaces(flat, method.upper()):
                yield method.upper(), template, path, views[op["operationId"]]


@pytest.mark.guard
def test_a_read_that_may_be_bound_naming_no_workspace_is_never_refused_for_naming_none(w, monkeypatch):
    """Every read `spans_workspaces` lets through, made by a person in two organisations."""
    wsvc.ensure_member(a_workspace("elsewhere"), w["jj"], M.OWNER)
    install = SlackInstallation.objects.create(team_id="T1", installed_by=w["jj"])
    ingest = SlackChannelIngest.objects.create(workspace=w["ws"], installation=install, agent=w["hal"], channel_id="C1",
                                               purpose="x")
    browser = _browser(w["jj"])
    browser.raise_request_exception = False
    no_network(monkeypatch)
    reads = [(t, path) for method, t, path, _view in _bindable(w) if method == "GET"]
    reads += [(t, t.format(ingest_id=ingest.pk)) for t, _path in reads if set(re.findall(r"{(.+?)}", t)) == {"ingest_id"}]
    refused = [t for t, path in reads if b"workspace-required" in getattr(browser.get(path), "content", b"")]
    assert len(reads) > 100 and not refused, f"add these to act_as._LISTS_BY_KEY: {refused}"


@pytest.mark.guard
def test_naming_the_workspace_changes_no_refusal_of_a_call_that_may_be_bound_without_it(w, monkeypatch):
    """Every call, writes included, made twice by a person in two organisations: naming no workspace, then naming one. A
    call refused only when it names none is one `spans_workspaces` must know, whatever helper refuses and in what words."""
    wsvc.ensure_member(a_workspace("elsewhere"), w["jj"], M.OWNER)
    browser = _browser(w["jj"])
    browser.raise_request_exception = False
    no_network(monkeypatch)
    spec, differ, reached = api_tools.tool_spec(api_tools.api_schema()), {}, 0

    def answer(method, path, query, body):
        with transaction.atomic():
            r = browser.generic(method, f"{path}?{query}", body, content_type="application/json")
            transaction.set_rollback(True)
        return r.status_code, r.json().get("detail") if r.status_code >= 400 and "json" in r.get("Content-Type", "") else ""

    for method, template, path, _view in _bindable(w):
        query, body = sample_input(spec, template, method)
        named = f"/api/w/{w['ws'].slug}{path.removeprefix('/api')}"
        none, one = answer(method, path, query, body), answer(method, named, query, body)
        reached += none[0] != 422
        if none[0] >= 400 and none != one:
            differ[f"{method} {template}"] = none
    assert reached > 500 and not differ, f"add these to act_as._LISTS_BY_KEY: {differ}"


#: Reached only with an agent named, whose workspace is then the one used.
_NEVER_ASKS = {"POST /api/recipes/runs/{ext_id}/copy": "resolve_target"}


@pytest.mark.guard
def test_no_call_that_may_be_bound_naming_no_workspace_asks_for_one(w):
    """The writes too, and the calls a made-up id never gets far enough in: from each route's code. A read with no id is
    left to the tests above, which make it."""
    asked = {f"{method} {t}": way for method, t, _path, view in _bindable(w)
             if (method != "GET" or "{" in t) and (way := asks_for_a_workspace(view))}
    for call, helper in _NEVER_ASKS.items():
        assert asked.pop(call, "").endswith(helper), f"{call} no longer reaches {helper}: take it off _NEVER_ASKS"
    assert not asked, f"add these to act_as._LISTS_BY_KEY: {asked}"
    views = route_views()
    assert asks_for_a_workspace(views["get_channel_ingest"]).endswith("_ingest_or_404 > request_workspace_slugs")
    assert asks_for_a_workspace(views["get_person"]) == "get_person > _workspace"
    assert asks_for_a_workspace(views["recipes_get"]) == "recipes_get > recipe_or_404"


def _pin(request):
    return getattr(request, "workspace_slug", None)


def _refuses_by_name(request, explicit):
    slug = (explicit or "").strip() or getattr(request, "workspace_slug", None) or ""
    if not slug:
        raise ValueError("no")


def _refuses_by_none(request):
    ws = request.workspace_slug
    if ws is None:
        raise ValueError("no")


def _refuses_by_else(request):
    if ws := getattr(request, "workspace_slug", None):
        return ws
    else:
        raise ValueError("no")


def _refuses_by_getter(request):
    if not _pin(request):
        raise ValueError("no")


def _refuses_in_words(found):
    if len(found) > 1:
        raise ValueError("it is in two of yours; name one: /api/w/<workspace>/things/")


def _checks_the_one_named(request, row):
    ws = getattr(request, "workspace_slug", None)
    if ws and row.workspace_id != ws:
        raise ValueError("not found")


def test_the_route_reader_knows_each_way_a_helper_refuses():
    for fn in (_refuses_by_name, _refuses_by_none, _refuses_by_else, _refuses_by_getter, _refuses_in_words):
        assert refuses_itself(fn), fn.__name__
    assert not refuses_itself(_checks_the_one_named)


def test_a_bound_write_cannot_be_asked_read_only(w):
    r = _ask(_login(w, _turn(w)), scope="read", bound_actions=[ADD])
    assert r.status_code == 422 and "ask for write" in r.json()["detail"]


def test_a_chat_with_no_agent_has_no_vault_to_bind(w):
    with pytest.raises(act_as.Refused, match="no vault of its own"):
        act_as.normalize_bound([ADD], agent=None)


# --- the approval page -----------------------------------------------------------------------------


def test_the_approval_page_says_only_this_and_offers_one_choice(w):
    r = _ask(_login(w, _turn(w)), scope="either", bound_actions=[ADD])
    card = _browser(w["jj"]).get(f"/api/approvals/{_approval(r.json()['id']).pk}").json()
    only = ("Only this: add new credentials IHME_GBD_EMAIL, IHME_GBD_PASSWORD to hal's vault "
            "(cannot change existing ones)")
    assert card["plan"][0] == only
    assert "do nothing else" in card["plan"][1]
    assert [c["label"] if isinstance(c, dict) else c[1] for c in card["choices"]] == ["Allow only this (30 min)"]


# --- what a bound credentials permission does --------------------------------------------------------


def test_it_adds_the_new_keys_it_names_to_its_own_agent(vault):
    token, grant = _bound_token(vault, [ADD])
    assert grant.scope == "write"
    r = _put(token, {"IHME_GBD_EMAIL": SECRET, "IHME_GBD_PASSWORD": SECRET + "!"})
    assert r.status_code == 200, r.content
    assert sorted(AgentCredential.objects.filter(agent=vault["hal"]).values_list("name", flat=True)) == KEYS


def test_it_adds_through_the_tenant_url_too(vault):
    token, _ = _bound_token(vault, [ADD])
    r = _put(token, {"IHME_GBD_EMAIL": SECRET}, prefix=f"/api/w/{vault['ws'].slug}")
    assert r.status_code == 200, r.content


def test_a_subset_of_the_keys_is_enough(vault):
    token, _ = _bound_token(vault, [ADD])
    assert _put(token, {"IHME_GBD_EMAIL": SECRET}).status_code == 200
    assert _put(token, {"IHME_GBD_PASSWORD": SECRET}).status_code == 200


def test_a_key_it_does_not_name_is_refused(vault):
    token, _ = _bound_token(vault, [ADD])
    r = _put(token, {"IHME_GBD_EMAIL": SECRET, "GITHUB_TOKEN": SECRET})
    assert r.status_code == 403 and "may add only" in r.json()["detail"] and "GITHUB_TOKEN" in r.json()["detail"]
    assert SECRET not in r.content.decode()
    assert not AgentCredential.objects.exists()


def test_a_key_already_set_is_never_changed(vault):
    set_agent_credentials(vault["hal"], {"IHME_GBD_EMAIL": "the-original"}, user=vault["jj"])
    before = AgentCredential.objects.get(agent=vault["hal"], name="IHME_GBD_EMAIL").value_zk
    token, _ = _bound_token(vault, [ADD])
    r = _put(token, {"IHME_GBD_EMAIL": SECRET})
    assert r.status_code == 403 and "already set" in r.json()["detail"]
    # Mixed with a new key: nothing is written at all.
    assert _put(token, {"IHME_GBD_EMAIL": SECRET, "IHME_GBD_PASSWORD": SECRET}).status_code == 403
    assert AgentCredential.objects.get(agent=vault["hal"], name="IHME_GBD_EMAIL").value_zk == before
    assert not AgentCredential.objects.filter(name="IHME_GBD_PASSWORD").exists()


def test_the_write_itself_refuses_an_existing_key_under_its_lock(vault):
    """The check before the route and the write are two moments; the write checks again."""
    set_agent_credentials(vault["hal"], {"IHME_GBD_EMAIL": "the-original"}, user=vault["jj"])
    with pytest.raises(ValueError, match="already set"):
        set_agent_credentials(vault["hal"], {"IHME_GBD_EMAIL": SECRET}, user=vault["jj"], add_only=True)


def test_the_route_adds_only_even_if_the_check_before_it_is_bypassed(vault, monkeypatch):
    set_agent_credentials(vault["hal"], {"IHME_GBD_EMAIL": "the-original"}, user=vault["jj"])
    token, _ = _bound_token(vault, [ADD])
    monkeypatch.setattr(act_as, "_credentials_add_refusal", lambda a, body: None)
    r = _put(token, {"IHME_GBD_EMAIL": SECRET})
    assert r.status_code == 422 and "already set" in r.json()["detail"]


def test_another_agents_vault_is_refused(vault):
    token, _ = _bound_token(vault, [ADD])
    r = _put(token, {"IHME_GBD_EMAIL": SECRET}, slug="eva")
    assert r.status_code == 403 and "bound to" in r.json()["detail"]
    assert not AgentCredential.objects.exists()


def test_an_unreadable_or_odd_body_is_refused(vault):
    token, _ = _bound_token(vault, [ADD])
    h = bearer_headers(token)
    for body in ("not json", json.dumps({"values": {}}), json.dumps({"values": {"IHME_GBD_EMAIL": SECRET},
                                                                      "extra": 1}), json.dumps([1])):
        r = Client().put("/api/agents/hal/credentials", body, content_type="application/json", **h)
        assert r.status_code == 403, body
    assert not AgentCredential.objects.exists()


EXCLUDED = [
    ("GET", "/api/tokens/"),
    ("POST", "/api/w/{ws}/tokens/"),
    ("GET", "/api/passkeys/"),
    ("POST", "/api/agents/hal/canopy-token"),
    ("PUT", "/api/agents/hal/vault/zk/values"),
    ("GET", "/api/agents/hal/credentials/status"),
    ("GET", "/api/agents/hal/credentials/resolve"),
    ("DELETE", "/api/agents/hal/credentials/IHME_GBD_EMAIL"),
    ("GET", "/api/vault/keyset"),
    ("PUT", "/api/vaults/00000000-0000-4000-8000-000000000001/zk/values"),
    ("POST", "/api/workspaces/{ws}/vaults"),
    ("GET", REQUESTS),
    ("POST", "/api/me/agent-login-requests/1/accept"),
    ("POST", "/api/harness/runners/00000000-0000-4000-8000-000000000001/mint"),
]


@pytest.mark.parametrize("method,path", EXCLUDED)
def test_it_reaches_no_other_exclusion(vault, method, path):
    token, _ = _bound_token(vault, [ADD])
    path = path.replace("{ws}", vault["ws"].slug)
    r = Client().generic(method, path, json.dumps({"values": {"IHME_GBD_EMAIL": SECRET}}),
                         content_type="application/json", **bearer_headers(token))
    assert r.status_code == 403, (method, path, r.status_code)
    assert "act-as-you permission" in r.json()["detail"]


def test_it_does_no_ordinary_read_or_write(vault):
    token, _ = _bound_token(vault, [ADD])
    h = bearer_headers(token)
    r = Client().patch("/api/agents/hal/turn-mode", json.dumps({"turn_mode": "auto"}),
                       content_type="application/json", **h)
    assert r.status_code == 403 and "bound to: add new credentials" in r.json()["detail"]
    assert Client().get("/api/agents/hal/", **h).status_code == 403


def test_a_read_scope_never_adds(vault):
    """No bound credentials request is approved read-only; were one, it adds nothing."""
    assert act_as.route_refusal("PUT", "/api/agents/hal/credentials", "read", is_tool=True, bound=[ADD],
                                body=json.dumps({"values": {"IHME_GBD_EMAIL": SECRET}}).encode())
    assert act_as.route_refusal("PUT", "/api/agents/hal/credentials", "read", is_tool=True, bound=[ADD],
                                precheck=True)


def test_an_unknown_stored_action_does_nothing(vault):
    """Fail closed on a bound action canopy does not know (a row from a later version, say)."""
    why = act_as.route_refusal("GET", "/api/agents/hal/", "write", is_tool=True,
                               bound=[{"kind": "everything"}])
    assert why and "does not know" in why


# --- a route action --------------------------------------------------------------------------------


def test_a_route_action_does_that_route_and_nothing_else(w):
    token, grant = _bound_token(w, [{"kind": "route", "method": "PATCH", "path": "/api/agents/hal/turn-mode"}])
    assert grant.requested_scope == "write"
    h = bearer_headers(token)
    ok = Client().patch("/api/agents/hal/turn-mode", json.dumps({"turn_mode": "auto"}),
                        content_type="application/json", **h)
    assert ok.status_code == 200, ok.content
    other = Client().patch("/api/agents/eva/turn-mode", json.dumps({"turn_mode": "auto"}),
                           content_type="application/json", **h)
    assert other.status_code == 403 and "bound to: PATCH /api/agents/hal/turn-mode" in other.json()["detail"]
    assert Client().get("/api/tokens/", **h).status_code == 403


def test_a_read_route_action_asks_for_read(w):
    r = _ask(_login(w, _turn(w)), scope="either",
             bound_actions=[{"kind": "route", "method": "GET", "path": "/api/agents/hal/"}])
    assert r.status_code == 201, r.content
    assert ActAsGrant.objects.get(pk=r.json()["id"]).requested_scope == "read"


# --- MCP: the same line ------------------------------------------------------------------------------


def test_mcp_lists_only_the_bound_route_and_adds_through_it(vault):
    token, grant = _bound_token(vault, [ADD])
    with _mcp_as(token):
        names = _tool_names()
        assert "set_agent_credentials" in names
        for gone in ("set_turn_mode", "get_agent", "list_tokens", "delete_agent_credential", "site_call"):
            assert gone not in names, gone
        async_to_sync(mcp.call_tool)("set_agent_credentials",
                                     {"slug": "hal", "values": {"IHME_GBD_EMAIL": SECRET}})
        with pytest.raises(ToolError, match="already set"):
            async_to_sync(mcp.call_tool)("set_agent_credentials",
                                         {"slug": "hal", "values": {"IHME_GBD_EMAIL": SECRET}})
        with pytest.raises(ToolError, match="may add only"):
            async_to_sync(mcp.call_tool)("set_agent_credentials", {"slug": "hal", "values": {"OTHER": SECRET}})
        with pytest.raises(ToolError, match="bound to"):
            async_to_sync(mcp.call_tool)("set_agent_credentials",
                                         {"slug": "eva", "values": {"IHME_GBD_PASSWORD": SECRET}})
        with pytest.raises(ToolError, match="act-as-you permission"):
            async_to_sync(mcp.call_tool)("set_turn_mode", {"slug": "hal", "turn_mode": "auto"})
    assert list(AgentCredential.objects.values_list("name", flat=True)) == ["IHME_GBD_EMAIL"]
    row = MCPAuditLog.objects.filter(tool="set_agent_credentials", ok=True).get()
    assert (row.user, row.acting_agent, row.act_as_grant) == (vault["jj"], "hal", str(grant.pk))


# --- no value is ever recorded ----------------------------------------------------------------------


def test_values_appear_in_no_record(vault, caplog):
    caplog.set_level(logging.DEBUG)
    token, grant, login = _bound_token(vault, [ADD], with_login=True)
    _put(token, {"IHME_GBD_EMAIL": SECRET})          # lands
    _put(token, {"IHME_GBD_EMAIL": SECRET})          # refused: already set
    _put(token, {"NOT_BOUND": SECRET})               # refused: not bound
    with _mcp_as(token):
        async_to_sync(mcp.call_tool)("set_agent_credentials", {"slug": "hal", "values": {"IHME_GBD_PASSWORD": SECRET}})
    grant.refresh_from_db()
    records = [json.dumps(grant.bound_actions), grant.reason, caplog.text,
               json.dumps(list(MCPAuditLog.objects.values("args_summary", "error")), default=str),
               json.dumps(list(Event.objects.values("summary", "payload")), default=str),
               json.dumps(_status(login, grant.pk).json(), default=str),
               json.dumps(_browser(vault["jj"]).get(REQUESTS).json(), default=str)]
    for text in records:
        assert SECRET not in text
    stored = AgentCredential.objects.get(agent=vault["hal"], name="IHME_GBD_EMAIL")
    assert SECRET not in json.dumps(stored.value_zk, default=str)
    requested = Event.objects.get(kind="act_as.requested")
    assert "IHME_GBD_EMAIL" in requested.payload["bound"]


def test_once_the_vault_has_a_key_the_machine_sends_zk1_with_its_kv(vault):
    """`canopy act-as add-credentials`: the agent's machine encrypts under the vault key it holds
    a copy of; plaintext would be sealed to today's readers and lost to machines approved later."""
    import os  # noqa: PLC0415

    from apps.agents.models import Agent  # noqa: PLC0415
    from tests.fixtures.vault_zk import ref  # noqa: PLC0415

    Agent.objects.filter(pk=vault["hal"].pk).update(zk_kv=1)
    token, _ = _bound_token(vault, [ADD])
    r = _put(token, {"IHME_GBD_EMAIL": SECRET})
    assert r.status_code == 409 and r.json()["error"] == "zk_vault_key_required"
    assert SECRET not in r.content.decode()
    value = ref.encrypt_value(os.urandom(32), str(vault["hal"].pk), "IHME_GBD_EMAIL", 1, SECRET, os.urandom(12))
    r = Client().put("/api/agents/hal/credentials", json.dumps({"values": {"IHME_GBD_EMAIL": value}, "kv": 1}),
                     content_type="application/json", **bearer_headers(token))
    assert r.status_code == 200, r.content
    assert AgentCredential.objects.get(agent=vault["hal"], name="IHME_GBD_EMAIL").value_zk == value
