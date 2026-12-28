"""Every write route of a covered object passes through that object's rule.

`@gate` makes a route say who may call it (tests/test_every_route_declares_its_gate.py); nothing checks
that its code asks. A rule for who may change what a specialty tells its adopters went live with every
knowledge-base write route skipping it, each with a true-looking gate. So this follows each write route's
code, into the helpers it calls, and fails one that never comes to a function that decides.

It proves the rule is reached, not that it is asked rightly, before the write or on every branch: that is the
behaviour tests' work, and the review scripts/access_review.py asks for. A write under another path, a tool
written by hand and a socket are not followed here. To cover another object, add a row.
"""
from __future__ import annotations

import ast
import functools
import importlib
import inspect
import json
import textwrap
import types
from dataclasses import dataclass, field

import pytest

from apps.agents import access as agent_access
from apps.agents import api as agents_api
from apps.agents import (
    api_github,
    api_project_files,
    api_specialty_sharing,
    contributors,
    gates,
    project_members,
    specialties,
    specialty_sharing,
    vault_gates,
)
from apps.agents.credentials import credential_resolve
from apps.agents.models import Agent
from apps.api.api import api
from apps.approvals import asker
from apps.canopy_sessions import access as session_access
from apps.canopy_sessions import api as session_api
from apps.canopy_sessions import api_people, filing, session_row
from apps.harness import schedule_services
from apps.huddles import checkins
from apps.mcp_apps_host import mcp_apps_views
from tests.fixtures.route_views import route_views

pytestmark = pytest.mark.guard

#: Calls followed from a view: it calls a helper, which calls the service that asks.
DEPTH = 5


@dataclass(frozen=True)
class Covered:
    paths: tuple[str, ...]
    #: The functions that decide. Reaching any one of them will do.
    rules: tuple[types.FunctionType, ...]
    #: A write that asks something else, and why that is right.
    not_covered: dict[str, str] = field(default_factory=dict)


_NOT_READ = "no adopter reads it: the specialty's card and guide do not carry it; editing the project is enough"
COVERED = {
    "a specialty": Covered(
        paths=("/api/workspace-projects/{workspace}/{handle}/", "/api/shared-specialties/"),
        rules=(specialties.require_define, specialties.may_define, specialties.settle, specialties.adopt,
               project_members.may_manage, specialty_sharing.may_offer, specialty_sharing.may_accept),
        not_covered={
            "create_milestone": _NOT_READ, "update_milestone": _NOT_READ, "delete_milestone": _NOT_READ,
            "post_project_update": _NOT_READ, "publish_project_update": _NOT_READ,
            "set_project_update_settings": "who publishes its updates, which no adopter reads: a workspace admin",
            "add_project_share": "who may read it, not what it says: an editor, inside its organisation",
            "remove_project_share": "as add_project_share",
            "drop_shared_specialty": "stops one agent working from it: whoever may change that agent (may_edit_agent)",
        }),
    "a chat session": Covered(
        paths=("/api/canopy-sessions/{session_id}/",),
        rules=(session_access.can_write, session_access.can_share, session_access.may_pull,
               session_access.owns_words, filing.move_refusal, mcp_apps_views.Viewer.may_act),
        not_covered={
            "settle_session": "the housekeeping: whoever runs it in that workspace (require_operator)",
            "continue_session": "starts the reader's own new chat; the one they read is not written",
            "ask_to_join": "a reader asks its owner to be added; the owner decides",
            "set_aside_my_key_copy": "only the caller's own copy, and only someone in it (_in_it_or_403)",
            "app_view_read": "a read of the site, with the viewer's own grant (mcp_apps_views.may_read)",
            "app_view_subscribe": "as app_view_read", "app_view_unsubscribe": "ends what any reader may start",
        }),
    "an agent": Covered(
        paths=("/api/agents/{slug}/",),
        rules=(gates.agent_for_work, gates.agent_for_edit, gates.agent_for_admin,
               agent_access.may_edit_agent, schedule_services._resolve_agent, vault_gates.agent_vault, Agent.is_admin,
               Agent.is_own_login, agents_api._may_transfer_owner, contributors.may_write_summary,
               contributors.may_delete_summary, checkins.may_write),
        not_covered={
            "create_machine_login": "the agent's own stored login with a device proof; a person's token is a 404",
            "put_aws_sealed_session": "only the person who approved that grant, on their own approval",
            "back_project": "a member's own stance; it changes nobody else's", "unback_project": "as back_project",
            "back_task": "as back_project", "unback_task": "as back_project",
            "add_my_device_zk_wraps": "a vault member's own machine, from their own copy of the key",
            "store_agent_vault_mint": "only the login that asked, with its machine's device proof",
            "abandon_agent_vault_mint": "only the login that asked",
            "delete_agent_github": "only the caller's own delegation", "check_agent_github": "a read",
        }),
}

#: Not followed. What only builds the answer: a rule asked in one tells the caller what they may do and stops no
#: write. And what lets a reader in, which is not leave to write.
NOT_FOLLOWED = (api_specialty_sharing._shared, api_project_files.get_project_files, api_people._participants,
                session_row.session_out, api_github._github_out, agents_api._detail, asker.tell_new_keys_safely,
                gates.agent_for_read, gates.project_or_404, credential_resolve.device_key_from_proof)
#: Decides only when called with this argument True; without it, it only looks the thing up.
ONLY_WITH = {session_api._session_or_404: "write", vault_gates.agent_vault: "manage"}
#: Rules asked as `agent.is_admin(user)`: found by name, since the source does not say what `agent` is.
METHODS = {"is_admin": Agent.is_admin, "is_own_login": Agent.is_own_login,
           "may_act": mcp_apps_views.Viewer.may_act}


@functools.cache
def _uses(fn: types.FunctionType) -> frozenset[types.FunctionType]:
    """The functions of this app that `fn` names: called, wrapped or handed on, imported inside it or above."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):  # built by a library: no source of ours
        return frozenset()
    names = dict(fn.__globals__)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = importlib.import_module("." * node.level + (node.module or ""), names.get("__package__"))
            for a in node.names:
                if not hasattr(module, a.name):
                    importlib.import_module(f"{module.__name__}.{a.name}")
                names[a.asname or a.name] = getattr(module, a.name)

    def value(node: ast.AST):
        if isinstance(node, ast.Name):
            return names.get(node.id)
        owner = value(node.value) if isinstance(node, ast.Attribute) else None
        if isinstance(node, ast.Attribute) and node.attr in METHODS and not isinstance(owner, types.ModuleType):
            return METHODS[node.attr]
        return getattr(owner, node.attr, None) if isinstance(owner, (types.ModuleType, type)) else None

    looks = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call) and not any(
        k.arg == ONLY_WITH.get(value(n.func)) and getattr(k.value, "value", None) is True for k in n.keywords)
        and value(n.func) in ONLY_WITH}
    found = (value(n) for n in ast.walk(tree) if isinstance(n, (ast.Name, ast.Attribute)) and id(n) not in looks)
    return frozenset(inspect.unwrap(f) for f in found
                     if isinstance(f, types.FunctionType) and f.__module__.startswith(("apps.", __name__)))


def reached(view) -> set[types.FunctionType]:
    seen: set[types.FunctionType] = set()
    layer = {inspect.unwrap(view)}
    for _ in range(DEPTH):
        layer = {f for fn in layer for f in _uses(fn)} - seen - set(NOT_FOLLOWED)
        seen |= layer
    return seen


@pytest.fixture(scope="module")
def writes() -> list[tuple[str, str]]:
    """(path, operationId) of every write route."""
    schema = json.loads(json.dumps(api.get_openapi_schema(), default=str))
    return [(path, op["operationId"]) for path, item in schema["paths"].items()
            for method, op in item.items() if method in ("post", "put", "patch", "delete")]


@pytest.mark.parametrize("thing", COVERED)
def test_every_write_route_asks_the_rule(writes, thing):
    covered, views = COVERED[thing], route_views()
    mine = {op for path, op in writes if path.startswith(covered.paths)}
    assert mine, f"no write route under {covered.paths}"
    skips = {op for op in mine if not reached(views[op]) & set(covered.rules)}
    new = sorted(skips - covered.not_covered.keys())
    assert not new, (
        f"These routes write {thing} and never ask who may: {new}. Ask one of "
        f"{[f'{f.__module__}.{f.__name__}' for f in covered.rules]} in the view or the service it calls. If the route "
        "is rightly decided by something else, add it to `not_covered` here with that reason.")
    stale = sorted(covered.not_covered.keys() - skips)
    assert not stale, f"`not_covered` names routes that are gone or now ask the rule (remove them): {stale}"


# ── the detector itself ─────────────────────────────────────────────────────────


def _asks_through_a_helper(project, user):
    specialties.require_define(user, project)


def _view_that_asks(request, project):
    return _asks_through_a_helper(project, request.user)


def _view_that_imports_as_it_goes(request, project):
    from apps.agents.specialties import may_define as allowed

    return allowed(request.user, project)


def _view_that_skips(request, project):
    project.save()


def _view_that_only_tells(request, grant):
    grant.save()
    return api_specialty_sharing._shared(request, grant)


def _view_that_looks_a_session_up(request, session_id):
    session = session_api._session_or_404(request, session_id)
    session.save()


def _view_that_asks_to_write(request, session_id):
    return session_api._session_or_404(request, session_id, write=True)


def test_looking_a_session_up_is_not_asking_to_write():
    rules = set(COVERED["a chat session"].rules)
    assert not reached(_view_that_looks_a_session_up) & rules and reached(_view_that_asks_to_write) & rules


@pytest.mark.parametrize("view,asks", [(_view_that_asks, True), (_view_that_imports_as_it_goes, True),
                                       (_view_that_skips, False), (_view_that_only_tells, False)])
def test_the_detector_sees_a_route_that_skips(view, asks):
    assert bool(reached(view) & set(COVERED["a specialty"].rules)) is asks
