"""A call no permission can make is refused when it is asked for, not after the person's passkey (`apps/api/never_act_as.py`).

Every route canopy serves as a tool is made here under a real act-as-you permission, by a person who may do everything
(a superuser who owns the workspace). A route that refuses even them, and is still accepted at the ask, fails.
"""
from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap

import pytest
from django.db import transaction
from django.test import Client, RequestFactory

from apps.account_menu import api as account_menu
from apps.api import never_act_as
from apps.api.errors import ProblemError
from apps.api.route_gates import VOCABULARY, gate
from apps.brain import person
from apps.contacts import services as contact_services
from apps.harness import act_as
from apps.harness.models import ActAsGrant
from apps.mcp import api_tools
from apps.passkeys import stepup
from apps.workspaces.testing import a_workspace
from tests.fixtures.route_inputs import no_network, sample_input
from tests.fixtures.route_reach import _uses
from tests.fixtures.route_views import route_views
from tests.test_act_as_bound_actions import _ask, _live_token, _login, _turn, w  # noqa: F401 — w is the fixture
from tests.token_helpers import bearer_headers

pytestmark = pytest.mark.django_db

#: Refused for what this person chose or holds, which another may not have: such a call may be asked for.
_ITS_OWN_REASON = {
    "POST /api/ddd/narratives/{slug}/move/": "their role in the workspace the body names",
    "POST /api/crypto/rotation-entries/{entry_id}/report": "whether they hold a copy of the key",
    "POST /api/hcp/v1/preferences/search": "whether they let agents use what they learned",
    "POST /api/hcp/v1/preferences/add": "whether they let agents learn about them",
    "GET /api/hcp/v1/preferences/{entry_id}": "whether they let agents use what they learned",
    "PUT /api/hcp/v1/preferences/{entry_id}": "whether they let agents learn about them",
    "DELETE /api/hcp/v1/preferences/{entry_id}": "whether they let agents learn about them",
}


#: Not found because this small world has no such thing, whoever asks.
_NOT_THERE = {
    "GET /api/workspace-app-store/{workspace}/detail": "an app in the store",
    "GET /api/workspace-app-store/{workspace}/screenshot": "an app in the store",
    "GET /api/harness/runner-releases/current": "a deployed runner",
    "GET /api/private-runners/used": "the workspace its query names",
    "GET /api/people/lookup/": "the person its query names",
    "GET /api/people/{person_id}/conversations/": "the agent its query names",
}
#: The addresses the sweep fills with a thing that exists: the agent, the workspace, the person themselves.
_REAL = re.compile(r"^/api/(?:agents/{slug}|(?:coaching/|brain/)?workspaces/{slug}|people/{person_id}|[^{]*{workspace})(?:/[^{]*)?$|^[^{]*$")


def _routes(person: str = "1"):
    """Every tool route no exclusion already refuses: (method, template, an address of it, its view)."""
    views = route_views()
    ids = {"integer": "1", "uuid": "00000000-0000-4000-8000-000000000001"}
    for template, item in api_tools.tool_spec(api_tools.api_schema())["paths"].items():
        in_a_workspace = template.startswith(
            ("/api/workspaces/{slug}", "/api/coaching/workspaces/{slug}", "/api/brain/workspaces/{slug}"))
        for method, op in item.items():
            if method.upper() not in act_as._METHODS:
                continue
            path = template
            for p in (*item.get("parameters", ()), *op.get("parameters", ())):
                if p["in"] == "path":
                    kind, name = p["schema"], p["name"]
                    known = {"slug": "dimagi" if in_a_workspace else "hal", "workspace": "dimagi"}.get(name, "x")
                    path = path.replace(f"{{{name}}}", person if name == "person_id" else ids.get(kind.get("format")) or ids.get(kind.get("type")) or known)
            if not act_as.excluded(path.rstrip("/"), method.upper()):
                yield method.upper(), template, path, views[op["operationId"]]


@pytest.mark.guard
def test_every_route_that_refuses_every_permission_is_refused_at_the_ask(w, monkeypatch):  # noqa: F811
    w["jj"].is_superuser = True
    w["jj"].save()
    token, _grant, _login_ = _live_token(w, "write")
    no_network(monkeypatch)
    agent, spec = Client(raise_request_exception=False), api_tools.tool_spec(api_tools.api_schema())
    accepted, answered, never, swept = {}, {}, 0, 0
    for method, template, path, _view in _routes(str(contact_services.person_for(user=w["jj"]).pk)):
        query, body = sample_input(spec, template, method)
        with transaction.atomic():
            r = agent.generic(method, f"/api/w/dimagi{path.removeprefix('/api')}?{query}", body,
                              content_type="application/json", **bearer_headers(token))
            transaction.set_rollback(True)
        swept += 1
        why = act_as.never_as_someone(method, path)
        never += bool(why)
        if why and r.status_code < 400:
            answered[f"{method} {template}"] = why
        # "Not found" for things that are all there is a gate that hides itself.
        hidden = r.status_code == 404 and method == "GET" and _REAL.match(template) is not None
        if (r.status_code == 403 or hidden) and not why:
            accepted[f"{method} {template}"] = r.json().get("detail") or r.json().get("title")
    assert not answered, f"these answer a permission, and the ask would refuse them: {answered}"
    known = {**_ITS_OWN_REASON, **_NOT_THERE}
    assert accepted.keys() == known.keys(), (
        "a route that refuses every permission says so with a shared check marked `@refuses_act_as` "
        f"(apps/api/never_act_as.py): {({k: v for k, v in accepted.items() if k not in known})}; "
        f"no longer refused, take off its list: {known.keys() - accepted.keys()}")
    assert swept > 900 and never > 80


def _asks_who_speaks(test) -> bool:
    """Whether an `if` holds for every act-as request: it asks if a turn speaks, or if this is no browser or person."""
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(_asks_who_speaks(v) for v in test.values)
    said = ast.unparse(test)
    return (isinstance(test, ast.Call) and said.endswith("speaks_for_a_turn(request)")
            or said.endswith("refusal(request) is not None")
            or said.startswith("not ") and said.endswith(("is_browser(request)", "is_person(request)")))


def _refuses_who_speaks(fn) -> bool:
    source = inspect.getsource(fn)
    return "(request)" in source and any(
        isinstance(node, ast.If) and isinstance(node.body[0], ast.Raise) and _asks_who_speaks(node.test)
        for node in ast.walk(ast.parse(textwrap.dedent(source))))


@pytest.mark.guard
def test_a_check_that_refuses_every_permission_is_marked():
    """The sweep's made-up ids stop at "not found" before some checks: those are found in the route's own code, and in
    the helpers it calls."""
    bare, looked = {}, 0
    for method, template, _path, view in _routes():
        if never_act_as.why_never(view):
            continue
        view = inspect.unwrap(view)
        for fn in (view, *_uses(view)):
            looked += 1
            if not hasattr(fn, never_act_as._MARK) and _refuses_who_speaks(fn):
                bare[f"{fn.__module__}.{fn.__name__}"] = f"{method} {template}"
    assert looked > 900
    for check in (stepup.require_browser, person.the_person, account_menu._the_person_themself):
        assert _refuses_who_speaks(check), check
    assert not bare, f"mark each with @refuses_act_as, or move its refusal to a check that is: {bare}"


def test_every_marked_check_refuses_the_person_with_the_most_rights(w):  # noqa: F811
    """A marked check refuses at the ask, for everyone: so it must refuse a superuser who owns the workspace."""
    w["jj"].is_superuser = True
    w["jj"].save()
    _token, grant, _login_ = _live_token(w, "write")
    route_views()  # loads every module that marks one
    assert len(never_act_as.CHECKS) >= 11
    for check in never_act_as.CHECKS:
        request = RequestFactory().get("/api/")
        request.user, request.auth_method = w["jj"], "act_as"
        request.auth_credential = act_as.credential(grant)
        args = [w["ws"].slug] if "slug" in inspect.signature(check).parameters else []
        with pytest.raises(Exception) as refused:  # noqa: PT011 — HttpError or ProblemError, told apart below
            check(request, *args)
        status = getattr(refused.value, "status_code", None) or getattr(refused.value, "status", None)
        assert status == 403, (check.__module__, check.__name__, refused.value)


#: Each was accepted, approved and then refused.
_NEVER = [
    ("GET", "/api/w/dimagi/brain/consent"), ("POST", "/api/w/dimagi/brain/outputs/7/fix"),
    ("DELETE", "/api/brain/workspaces/dimagi/groups/x/"), ("GET", "/api/coaching/workspaces/dimagi/learning-mode/"),
    ("POST", "/api/w/dimagi/meetings/"), ("POST", "/api/w/dimagi/products"), ("PUT", "/api/workspaces/dimagi/repair-agent"),
    ("POST", "/api/me/start-at-once/"), ("PUT", "/api/account-menu/entries/x/children"),
    ("POST", "/api/w/dimagi/salesforce/meetings"), ("POST", "/api/system/operators"),
    ("POST", "/api/w/dimagi/brain/knowledge/proposals/7"), ("POST", "/api/w/dimagi/brain/runs/7/reread"),
    ("POST", "/api/checkins/runs/7/finished"), ("GET", "/api/slack-ingests/7/transcript"),
    ("GET", "/api/w/dimagi/canopy-sessions/asked-review/messages"),
    ("GET", "/api/people/7/page/"), ("GET", "/api/w/dimagi/people/7/page/audit/"), ("GET", "/api/people/7/page/searches/"),
    ("GET", "/api/w/dimagi/brain/progress"), ("PUT", "/api/w/dimagi/brain/autonomy/level"),
]


@pytest.mark.parametrize(("method", "path"), _NEVER)
def test_a_call_no_permission_can_make_is_refused_when_asked(w, method, path):  # noqa: F811
    r = _ask(_login(w, _turn(w)), scope="write" if method != "GET" else "read",
             bound_actions=[{"kind": "route", "method": method, "path": path}])
    assert r.status_code == 422 and "no permission makes" in r.json()["detail"], r.content
    assert not ActAsGrant.objects.exists()


def test_a_call_for_the_whole_server_whose_body_may_name_any_workspace_needs_a_general_permission(w):  # noqa: F811
    """What the person approves shows one workspace, and the call may change another, so it is not bound; a general
    permission still makes it."""
    a_workspace("elsewhere")
    w["jj"].is_superuser = True
    w["jj"].save()
    for path in ("/api/w/dimagi/app-email-server", "/api/app-email-server"):
        r = _ask(_login(w, _turn(w)), scope="write", bound_actions=[{"kind": "route", "method": "PATCH", "path": path}])
        assert r.status_code == 422 and "general permission" in r.json()["detail"], r.content
    assert not ActAsGrant.objects.exists()
    token, _grant, _login_ = _live_token(w, "write")
    r = Client().patch("/api/w/dimagi/app-email-server", json.dumps({"workspace": "elsewhere", "limits": {}}),
                       content_type="application/json", **bearer_headers(token))
    assert r.status_code == 200, r.content


@pytest.mark.guard
def test_a_body_that_names_a_workspace_the_person_is_not_in_is_refused_or_not_bindable(w, monkeypatch):  # noqa: F811
    """A bound call is refused when its body names another workspace than the address. So a call that may do that under a
    general permission is one the ask must refuse, not one refused after the approval."""
    a_workspace("elsewhere")
    w["jj"].is_superuser = True
    w["jj"].save()
    token, _grant, _login_ = _live_token(w, "write")
    no_network(monkeypatch)
    agent, spec, reached, named = Client(raise_request_exception=False), api_tools.tool_spec(api_tools.api_schema()), {}, 0
    repo = {"repo": "https://github.com/acme/thing", "slug": "thing"}
    past_validation = {"/api/agents/scaffold": repo, "/api/agents/scaffold/check": repo,
                       "/api/canopy-sessions/slack/share": {"channel": "#general", "summary": "Done"}}
    for method, template, path, view in _routes():
        query, body = sample_input(spec, template, method)
        if method == "GET" or not never_act_as.body_names_a_workspace(view) or not act_as.spans_workspaces(path.rstrip("/"), method) \
                or act_as.never_as_someone(method, path):
            continue
        named += 1
        with transaction.atomic():
            r = agent.generic(method, f"/api/w/dimagi{path.removeprefix('/api')}?{query}",
                              json.dumps({**json.loads(body or "{}"), **past_validation.get(template, {}), "workspace": "elsewhere"}),
                              content_type="application/json", **bearer_headers(token))
            transaction.set_rollback(True)
        if r.status_code not in (400, 403, 404, 409) and not never_act_as.body_may_name_any_workspace(view):
            reached[f"{method} {template}"] = (r.status_code, r.content[:300])
    assert named > 10 and not reached, reached


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/api/w/dimagi/meetings/"), ("GET", "/api/w/dimagi/brain/outputs/"), ("GET", "/api/w/dimagi/brain/knowledge/proposals"),
    ("GET", "/api/workspaces/dimagi/repair-agent"), ("GET", "/api/account-menu/"), ("GET", "/api/w/dimagi/products"),
    ("GET", "/api/me/start-at-once/"),
    # Whether these are refused depends on the person: a superuser, or an admin who confirms only in a browser.
    ("POST", "/api/crypto/rotation-campaigns/7/cancel"), ("PUT", "/api/agents/hal/github"),
])
def test_a_call_some_person_may_make_is_still_asked_for(w, method, path):  # noqa: F811
    r = _ask(_login(w, _turn(w)), scope="write" if method != "GET" else "read",
             bound_actions=[{"kind": "route", "method": method, "path": path}])
    assert r.status_code == 201, r.content


# --- reading a route's code -------------------------------------------------------------------


@never_act_as.refuses_act_as("no")
def _check(request):
    raise ProblemError(403, "no")


never_act_as.CHECKS.remove(_check)


def _helper(request, change):
    _check(request)
    return change()


def _in_a_helper(request):
    return _helper(request, lambda: 1)


def _after_a_raise(request):
    if not request:
        raise ProblemError(404, "none")
    with transaction.atomic():
        _check(request)


def _on_both_sides(request):
    if request.user:
        _check(request)
    else:
        _helper(request, None)


def _tried(request):
    try:
        _check(request)
    except ProblemError as e:
        raise ProblemError(409, "other") from e


def _only_sometimes(request):
    if request.user:
        _check(request)


def _after_a_return(request):
    if request.user:
        return 1
    _check(request)


def _swallowed(request):
    try:
        _check(request)
    except ProblemError:
        pass


def _maybe(request):
    return request.user and _check(request)


def _handed_on(request):
    return lambda: _check(request)


def _another(request, _check):
    _check(request)


@pytest.mark.parametrize("view", [_check, _in_a_helper, _after_a_raise, _on_both_sides, _tried])
def test_a_check_a_call_always_comes_to_counts(view, monkeypatch):
    monkeypatch.setattr(_helper, "__module__", "apps.x")
    never_act_as._always_refused.cache_clear()
    assert never_act_as.why_never(view) == "no"


@pytest.mark.parametrize("view", [_only_sometimes, _after_a_return, _swallowed, _maybe, _handed_on, _another])
def test_a_check_a_call_may_miss_does_not_count(view):
    assert never_act_as.why_never(view) == ""


def test_every_gate_label_says_whether_a_person_can_meet_it():
    """A new label is put on one side or the other, so a gate that answers "not found" is not missed."""
    persons = {
        "anonymous", "token-link", "authenticated", "self", "member", "content.write", "agent.work", "session.drive",
        "events.write", "logs.read", "members.manage", "integrations", "runners.route", "retention.manage",
        "admission.manage", "projects.decide", "brain.manage", "sessions.operate", "own", "control", "agent-edit",
        "agent-admin", "agent-owner", "vault-admin", "project-admin", "project-member", "app-guest", "session-acl",
        "turn-content", "runner", "runner-admin", "fleet-admin", "runner-holds-agent", "signed-link", "host",
        "beta-reviewer", "superuser", "fleet-holder", "hcp-grant", "secret-request", "sign-off-approver"}
    assert persons ^ never_act_as.NOT_A_PERSONS == VOCABULARY


def test_a_gate_only_an_agent_meets_counts():
    assert never_act_as.why_never(gate("agent-login", kind="action")(lambda request: None))
    assert not never_act_as.why_never(gate("agent-login", "agent-admin", kind="action")(lambda request: None))
