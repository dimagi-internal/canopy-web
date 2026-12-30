"""A pull request that adds or alters an access rule carries an adversarial review made before it merges.

    uv run python scripts/access_review.py                 # what this branch changed, and the section to fill in
    uv run python scripts/access_review.py --history 200   # which of the last 200 merged changes it would stop

CI runs it in the required job itself, `Backend tests`: on every pull request, and again in the merge queue, where the
text may have changed since. Each run reads the text as it is then. An edit of the review runs that one job again
(scripts/rerun_access_review.py). On a push and on a schedule it passes: the change had to pass to get there.

In the merge queue it first asks of EVERY pull request, whatever it changes, that what is about to merge holds the newest
commit of its branch (`_is_queued`): GitHub merges the commit it queued, and says nothing of one pushed since.

What is an access rule is declared below:
  - RULE_FILES, and every `access.py` and `gates.py` under apps/;
  - anything under apps/ whose name asks who may (RULE_NAME: `may_…`, `visible_to`, `_require_superuser`, …);
  - any other function or method under apps/ that itself refuses a caller, up to its last refusal: it raises or returns
    something with a literal 403 in it, or takes the request or the user and raises or returns a 404 that comes first or as
    the status (`_refusal`), before the change or after it;
  - in a file listed for some of its names, the constants that say who or what (CONSTANT);
  - the gate of a route or tool that exists (its `@gate`, `auth=` and guards such as `@login_required`), followed by
    the view's name and by the route's path, so a renamed view keeps it, by another HTTP method too; and a new route or
    tool whose gate is only a weak one (WEAK_GATES), has `auth=None`, or cannot be read here because it is not a literal
    `@gate("…")` (tests/test_every_route_declares_its_gate.py refuses such a gate, so no other file can change one);
  - the `auth=` of a router that exists, and a new router with `auth=None`;
  - the settings that decide who gets in (SETTING), where the deployment sets them, and in every CloudFormation template
    the roles, the policies, the security groups and which of them a machine wears;
  - the CI job that runs this check, the workflow and the script that run it again after an edit (EDITED), and a file in scripts/ that would be imported in place of a module
    this check uses.
Only code counts: a comment, a docstring or a moved line is no change. So a new rule in a new file is caught by its
name or by its refusal: call it `may_…`, or list its file.
Above a refusal all code counts but a line that logs, so a `select_related` there stops though it decides nothing.

Left alone, on purpose: a view's body and the queries in it, a filter or a helper that answers yes, no or nothing
under a name RULE_NAME does not know in a file not listed, a refusal whose 403 is not written where it is raised or
returned (an exception under a name that does not say so, or whose class holds the status), a 404 from a helper that
takes neither `request` nor `user`, or that comes after other arguments, a 401, a route whose path and view name both
change (it is a new one), a setting put in place by something else than an assignment or an import, or changed
through another name, a data migration that changes who holds what, a value set outside this repository, and which
other jobs the required CI job waits for. Nor can this check guard itself in CI: a pull request that takes its
step out of the workflow is not checked there, only by running this script on the branch and by
tests/test_access_review.py, which holds the step in place.

The review is a section of the pull request's text that carries a fingerprint of the changed rules as they are
now. Change a rule again and the fingerprint moves, so a review of an earlier version does not count; a rebase
or a change elsewhere leaves it alone. What its attempts tried names each changed rule, so a review of other rules
does not count either. It also says whether the change widens access and, when it does, links the owner's yes: merged
work goes live with anyone's next deploy, so that yes comes before the merge. A change that widens nothing says why
not, and needs none. The check cannot tell who did the review, that the attempts were made again, or that what is said
of the access is true.
"""
from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVERYTHING = None
#: Path -> the names in it that are access rules, or EVERYTHING: the file is nothing else.
RULE_FILES: dict[str, tuple[str, ...] | None] = {
    # Workspaces: who is a member, what a role may do, what a request reaches.
    "apps/workspaces/permissions.py": EVERYTHING,
    "apps/workspaces/role_cap.py": EVERYTHING,
    "apps/workspaces/guests.py": EVERYTHING,
    "apps/workspaces/teams.py": EVERYTHING,
    "apps/workspaces/login_gate.py": EVERYTHING,
    "apps/workspaces/access_requests.py": ("_domain_matches", "requestable_workspaces", "_approve"),
    "apps/workspaces/invites.py": ("accept_invite",),
    "apps/common/rolesets.py": EVERYTHING,
    "apps/workspaces/api.py": ("_require_may_manage",),
    "apps/workspaces/services.py": (
        "ensure_member", "_GUEST", "_better", "_read_pin", "_rows", "descendant_slugs", "descendant_map", "tree_roots",
        "covering_pins", "is_last_owner", "_guarded_owner_mutation",
        "_direct_slugs", "inherited_roles", "_inherited_roles_of", "inherited_owner_slugs",
        "user_workspace_slugs", "is_member", "_inherited_role", "membership", "_uncapped_membership",
        "member_roles", "member_roles_of", "_raw_roles_of", "member_role", "guest_scope", "guest_app_roles",
        "has_role_at_least", "pinned_read_scope", "read_scope", "write_scope", "tree_scope", "member_scope",
        "_site_outsider", "request_workspace_slugs", "request_write_slugs", "request_member_slugs",
        "request_workspace_slugs_at_least", "set_member_role", "add_tree_member", "_grant",
        "creation_workspace"),
    # Agents: who may use, change or run one.
    "apps/agents/grants.py": EVERYTHING,
    "apps/agents/roles.py": EVERYTHING,
    "apps/agents/roleadmin.py": EVERYTHING,
    "apps/agents/member_access.py": EVERYTHING,
    "apps/agents/member_roles.py": EVERYTHING,
    "apps/agents/project_members.py": EVERYTHING,
    "apps/agents/specialties.py": EVERYTHING,
    "apps/agents/specialty_sharing.py": EVERYTHING,
    "apps/agents/turn_context.py": EVERYTHING,
    "apps/agents/published_profiles.py": EVERYTHING,
    "apps/agents/holding.py": EVERYTHING,
    "apps/agents/standings.py": EVERYTHING,
    "apps/agents/credentials/licenses.py": EVERYTHING,
    "apps/agents/vault_gates.py": EVERYTHING,
    "apps/agents/credentials/vault_members.py": EVERYTHING,
    "apps/agents/models/agent.py": ("is_admin", "is_own_login"),
    "apps/agents/api.py": ("_admin_change_gate", "_license_target"),
    "apps/agents/services/projects.py": ("project_read_q", "task_read_q", "shared_with_q"),
    "apps/agents/api_kb.py": ("_steward",),
    "apps/agent_runs/api.py": ("_store_for",),
    "apps/approvals/api_aws_roles.py": ("_sealed_grant",),
    # Sessions, turns and what a login or a token may reach.
    "apps/canopy_sessions/api.py": ("_session_or_404", "_session_by_key_or_404"),
    "apps/canopy_sessions/lineage_api.py": ("_session_by",),
    "apps/canopy_sessions/housekeeping.py": ("require_operator",),
    "apps/canopy_sessions/consumers.py": ("_EDIT_ROLES", "_EDIT_ACTIONS"),
    "apps/canopy_sessions/page_access.py": EVERYTHING,
    "apps/harness/turn_access.py": EVERYTHING,
    "apps/harness/turn_queries.py": ("visible_sessions", "visible_turns_qs"),
    "apps/harness/runner_queries.py": (
        "runner_read_q", "_runner_owned_q", "_runners_serving_q", "listed_runners", "machine_runners"),
    "apps/harness/dispatch_approval.py": ("check",),
    "apps/harness/schedule_services.py": ("_creator",),
    "apps/harness/turn_asker.py": EVERYTHING,
    "apps/harness/turn_gates.py": EVERYTHING,
    "apps/harness/act_as.py": EVERYTHING,
    "apps/harness/acting_person.py": EVERYTHING,
    "apps/harness/fleet_admins.py": EVERYTHING,
    "apps/harness/runner_auth.py": EVERYTHING,
    "apps/harness/caller_tokens.py": (
        "is_caller_scoped", "canopy_tool_globs", "reading_run", "rest_refusal", "_judge", "_works_for_its_manager",
        "_handed_to_session", "_session_works_on", "_sensitive_grant", "drives_the_page", "reads_its_chat_secrets"),
    "apps/harness/sensitivity.py": (
        "is_conversation_person", "people_in", "reads_content", "hears_live", "sealed_call_for", "sealed_key_for",
        "request_is_chat_surface", "scope_is_chat_surface", "request_is_panel_browser"),
    "apps/tokens/middleware.py": (
        "_limit_caller_reach", "_act_as_mcp_refusal", "minting_refusal", "issued_for_a_turn_or_machine",
        "_apply_acting_cap"),
    "apps/mcp/act_as_scope.py": ("refusal",),
    "apps/embedding/delegation.py": EVERYTHING,
    "apps/embedding/embed_apps.py": ("require", "apps_for", "resolve_site"),
    "apps/host_grants/self_host.py": ("SCOPE_TOOLS", "WRITABLE_SCOPES", "PAGE_SCOPES"),
    "apps/slack/services.py": ("_reaches_through_a_workspace_line", "private_refusal"),
    "apps/slack/ingest_api.py": ("_agent_reads",),
    "apps/agents/agent_card.py": ("_contact_token_reaches",),
    "apps/contacts/hcp_api.py": ("_principal", "_person_principal"),
    "apps/contacts/hcp/grants.py": ("within_grant",),
    "apps/contacts/contact_api.py": ("_bound", "_tenant_for", "_app_viewer"),
    "apps/contacts/contact_hcp_api.py": ("_person",),
    "apps/mail/caller_thread.py": EVERYTHING,
    "apps/mail/api.py": ("_set_sign_in",),
    "apps/connections/api_turns.py": ("_turn_agent",),
    "apps/meetings/api.py": ("_actor",),
    "apps/runs/api.py": ("_workspace_slugs",),
    # Who gets in at all.
    "apps/api/auth.py": EVERYTHING,
    "apps/common/auth_domains.py": EVERYTHING,
    "apps/common/auth_adapter.py": EVERYTHING,
    "apps/common/password_auth.py": EVERYTHING,
    "apps/realtime/channels_auth.py": EVERYTHING,
    "apps/realtime/origin.py": EVERYTHING,
    "apps/system/operators.py": EVERYTHING,
    "apps/passkeys/stepup.py": EVERYTHING,
    "apps/common/mfa_enforcement.py": EVERYTHING,
    "apps/common/admin_access.py": EVERYTHING,
    "apps/api/tenancy.py": EVERYTHING,
    # What an anonymous visitor reaches.
    "apps/common/middleware.py": EVERYTHING,
    "config/urls.py": EVERYTHING,
    "config/asgi.py": EVERYTHING,
    # Apps, and who learns from what.
    "apps/workspace_apps/scope.py": EVERYTHING,
    "apps/workspace_apps/api.py": ("_public", "_space"),
    "apps/workspace_apps/api_email.py": ("_maintained",),
    "apps/brain/actor.py": EVERYTHING,
    "apps/brain/person.py": EVERYTHING,
    "apps/brain/knowledge/visibility.py": EVERYTHING,
    "apps/brain/api_knowledge.py": ("_vis",),
    "apps/brain/api_run.py": ("_run_of",),
    "apps/brain/api_state.py": ("_viewer",),
    "apps/brain/consent.py": EVERYTHING,
    "apps/brain/eligibility.py": EVERYTHING,
    "apps/brain/readers.py": EVERYTHING,
    "apps/brain/learning_reads.py": EVERYTHING,
    "apps/contacts/viewers.py": EVERYTHING,
    "apps/contacts/session_reviewers.py": EVERYTHING,
    # This check: what it covers, and what it asks for.
    "scripts/access_review.py": EVERYTHING,
    "scripts/rerun_access_review.py": EVERYTHING,
}
#: A file (or a package) of this name anywhere under apps/ is access rules and nothing else.
RULE_FILE_NAMES = ("access.py", "gates.py")
#: The names this code gives the question "who may": a function so named is a rule wherever it is. A word that also
#: names something else here (`refusal`, `grant`, `…_q`, `…_or_404`, `require_…`) counts only beside a person, a role or one
#: of the things access is given to.
RULE_NAME = re.compile(r"_*(?:" + "|".join((
    r"(?:may|can)(?:_\w+)?",
    r"(?:\w+_)?(?:person|user|agent|actor|owner|creator|operator|caller|device|runner|role|site|check|still|require)"
    r"_(?:may|can)(?:_\w+)?",
    r"(?:\w+_)?visible(?:_\w+)?", r"(?:readable|editable)(?:_\w+)?", r"reachable(?:_\w+)?",
    r"(?:\w+_)?(?:read|readable|visibility|owned|member|tenant|shared_with)_q",
    r"(?:\w+_)?allowed(?:_\w+)?", r"allows(?:_\w+)?", r"permitted",
    r"require_(?:\w+_)?(?:superuser|admin|owner|person|publisher|manage|manager|maintain|edit|editor|writer|operator|control|"
    r"holder|member|rights)(?:_\w+)?",
    r"(?:is_)?manager", r"is_(?:\w+_)?(?:admin|member|owner|eligible|authorized)", r"\w+_administers", r"holds_role",
    r"(?:agent|runner|project|capability|canopy|vault|workspace)_admin",
    r"authority", r"authorize", r"authenticate(?:_\w+)?", r"(?:\w+_)?has_(?:\w+_)?(?:access|permission)",
    r"(?:\w+_)?(?:owner|admin|editor|writer)_slugs", r"\w+_or_403", r"own_\w+_or_404",
    r"(?:\w+_)?(?:session|turn|runner|agent|fleet|workspace|member|admin|own|owned|tree|thread|theirs|key|attachment|review)_or_404",
    r"need(?:_(?:rights|full|on_thread))?", r"own(?:ed)?_(?:runner|domain)", r"(?:slot_|check_)?writer", r"(?:\w+_)?for_write",
    r"usable_(?:agents?|domains?|q)", r"admits_\w+", r"managed|managing|manages(?:_\w+)?", r"refuse_outsiders",
    r"(?:check|assert|verify|ensure)_(?:\w+_)?(?:access|admin|owner|member|permission)",
    r"\w+_or_superuser", r"\w+_unless_(?:\w+_)?(?:superuser|admin|owner|member|operator)",
)) + ")")
#: A constant, in a file listed for some of its names, that holds who may or what they reach.
CONSTANT = re.compile(r"_*(?:[A-Z]+_)*(?:ROLES|CREDENTIALS|PERMISSIONS|SCOPES|KINDS|TOOLS|DOMAINS|OPERATORS|Q)")
#: A decorator, beside `@gate`, that decides who gets to a view.
GUARD = re.compile(rf"\w+_required|user_passes_test|csrf_exempt|{RULE_NAME.pattern}")
#: How the gate of a route starts when it is not a literal `@gate("…")`.
UNREAD = "not a literal:"
#: How a function refuses a caller, beside a literal 403 or 404: the exceptions and helpers that say so by their names.
FORBIDS = re.compile(r"PermissionDenied|PermissionError|NotAllowed|\w*[Ff]orbidden\w*")
NOT_THERE = re.compile(r"Http404|_*not_found|\w*NotFound")
#: A line that only logs.
LOGS = re.compile(r"\w*log(?:ger)?\.(?:debug|info|warning|error|exception|critical|log)\(")
#: The parameters that say a function is asked about a caller.
ASKERS = {"request", "user"}
ROUTE_DECORATORS = ("get", "post", "put", "patch", "delete", "api_operation")
#: Who may call each tool written by hand; each entry is a gate, like a route's.
TOOL_GATES = ("apps/api/route_gates.py", "HAND_TOOL_GATES")
#: Gates (apps/api/route_gates.py) that let in anyone, anyone signed in, or anyone in the workspace at all. A new route
#: or tool with nothing narrower leaves who may use it to its view, so it is reviewed. `self` is not one: it says the
#: route touches the caller's own rows only.
WEAK_GATES = frozenset({"anonymous", "token-link", "signed-link", "authenticated", "member", "app-guest"})
#: The settings that decide who gets in, or whom a proof of identity is taken from.
SETTING = (r"(?:AUTH|ACCOUNT|SOCIALACCOUNT|MFA|CORS|CSRF)_\w+|AUTHENTICATION_BACKENDS|REQUIRE_AUTH|MIDDLEWARE|"
           r"ALLOWED_HOSTS|PASSKEY_(?:RP_ID|ORIGINS)|AGENT_LOGIN_DOMAINS|MAIL_RESERVED_DOMAINS|\w+_AUTHSERV_ID|CANOPY_FLEET_HOLDERS|"
           r"CANOPY_BETA_REQUESTS_TO|CANOPY_TRUSTED_PROXY_HOPS|CANOPY_AWS_ROLE_AGENTS|HCP_PEOPLE|"
           r"HCP_SERVICE_AUDIENCE|MCP_APPS_HOST_ORIGINS|DJANGO_SETTINGS_MODULE|DEBUG|"
           r"SESSION_COOKIE_SAMESITE|_passkey_origins|CANOPY_(?:APP_JOB_)?AWS_ROLES|CANOPY_AWS_SEALED_ONLY_ROLES|"
           r"_AWS_READ_NEVER")
SETTINGS_FILE = re.compile(r"config/settings/(?!(?:test|pgtest|e2e_sqlite|development)\.py)\w+\.py")
#: In a CloudFormation template, the property that says which security groups a machine wears.
WEARS = re.compile(r"\w*SecurityGroup(?:Id)?s|GroupSet")
#: Of a security group, what is words.
GROUP_WORDS = ("Tags", "GroupDescription", "Description")
#: A CloudFormation template: where the deployment gives those settings their values, and AWS its roles and policies.
DEPLOYED = re.compile(r"(?!.*\btests/).*\.cfn\.ya?ml")
IMAGE = "Dockerfile"
#: A module of this name beside the script would be imported in place of the one it means.
SHADOWS = re.compile(rf"scripts/(?:{'|'.join(sorted(sys.stdlib_module_names | {'yaml'}))})(?:\.py|/.+)")
WORKFLOW = ".github/workflows/ci.yml"
#: The one that runs the check again when the text is edited, with a token that writes.
EDITED = ".github/workflows/access-review-edited.yml"
#: The job in it that the merge queue requires.
REQUIRED_CHECK = "Backend tests"
HEADING = "Access rule review"
#: How many ways round the rule a review tried, at least.
ATTEMPTS = 3


# ── what changed ────────────────────────────────────────────────────────────────


def _without_words(tree: ast.Module) -> ast.Module:
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and ast.get_docstring(n) is not None:
            n.body = n.body[1:] or [ast.Pass()]
    return tree


def _name(decorator: ast.expr) -> str:
    called = getattr(decorator, "func", decorator)
    return getattr(called, "id", getattr(called, "attr", ""))


def _routes(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.Call]:
    return [d for d in node.decorator_list if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
            and d.func.attr in ROUTE_DECORATORS]


def _assigned(node: ast.Assign | ast.AnnAssign | ast.AugAssign) -> list[tuple[str, ast.stmt]]:
    """Each name an assignment sets, with the assignment of it alone where that can be told: `A, B = x, y` is two."""
    def names(target: ast.expr) -> list[str]:
        target = target.value if isinstance(target, ast.Starred) else target
        return [n for t in target.elts for n in names(t)] if isinstance(target, (ast.Tuple, ast.List)) and target.elts else [
            ast.unparse(target)]

    def split(target: ast.expr, value: ast.expr) -> list[tuple[str, ast.stmt]]:
        to, ones = getattr(target, "elts", ()), getattr(value, "elts", ())
        used = {n.id for n in ast.walk(value) if isinstance(n, ast.Name)}
        if isinstance(target, (ast.Tuple, ast.List)) and to and len(to) == len(ones) and not used & {
                n.id for n in ast.walk(target) if isinstance(n, ast.Name)} and not any(
                isinstance(e, ast.Starred) for e in (*to, *ones)):
            return [pair for t, v in zip(to, ones, strict=True) for pair in split(t, v)]
        whole = ast.copy_location(ast.Assign([target], value), node)
        return [(name, whole) for name in names(target)]

    return [pair for t in node.targets for pair in split(t, node.value)] if isinstance(node, ast.Assign) else [
        (ast.unparse(node.target), node)]


def _bound(tree: ast.Module) -> dict[str, str]:
    """name -> the statement that binds it, for a file's imports and constants."""
    return {name: ast.unparse(n) for n in tree.body if isinstance(n, (ast.Assign, ast.AnnAssign, ast.ImportFrom))
            for name in ([a.asname or a.name for a in n.names] if isinstance(n, ast.ImportFrom) else
                         [ast.unparse(t) for t in getattr(n, "targets", None) or [n.target]])}


def _gate(node: ast.FunctionDef | ast.AsyncFunctionDef, bound: dict[str, str]) -> str:
    """Who may call a view: its `@gate`'s labels and whether a browser steps up, its route's `auth=`, its guards; ""
    when it has none. What kind of write it is says nothing about who. A route's gate that is not a literal is all its
    other decorators, with what the names in them are bound to."""
    routes, said = _routes(node), []
    gates = [d for d in node.decorator_list if isinstance(d, ast.Call) and _name(d) == "gate"]
    for d in gates:
        steps = any(k.arg == "step_up" and getattr(k.value, "value", None) is True for k in d.keywords)
        said.append(f"{sorted(ast.unparse(a) for a in d.args)} step_up={steps}")
    if routes and not (gates and all(isinstance(a, ast.Constant) for d in gates for a in d.args)
                       and all(k.arg for d in gates for k in d.keywords)):
        others = [d for d in node.decorator_list if d not in routes]
        names = sorted({n.id for d in others for n in ast.walk(d) if isinstance(n, ast.Name)} & bound.keys())
        said = [UNREAD, *map(ast.unparse, others), *(bound[n] for n in names)]
    said += sorted({f"auth={ast.unparse(k.value)}" for d in routes for k in d.keywords if k.arg == "auth"})
    return " ".join(said + [ast.unparse(d) for d in node.decorator_list if GUARD.fullmatch(_name(d))])


def _refusal(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """What a function that itself refuses a caller does, up to the last statement that refuses; "" for any other. Refusing
    is a 403 anywhere in what is raised or returned, or in one that takes the request or the user a 404, first or as the
    status. A refusal's wording and what is logged are left out."""
    asked = any(a.arg in ASKERS for a in ast.walk(node.args) if isinstance(a, ast.arg))
    status = ("status", "status_code", "code")

    def value(n: ast.AST) -> object:
        return getattr(n, "value", None) if isinstance(n, ast.Constant) else getattr(n, "attr", None)

    def says_403(n: ast.AST) -> bool:  # but for a comparison: that reads somebody else's refusal
        return not isinstance(n, ast.Compare) and (
            value(n) in (403, "FORBIDDEN") or any(map(says_403, ast.iter_child_nodes(n))))

    def refuses(n: ast.AST) -> bool:
        if isinstance(n, (ast.Raise, ast.Return)) and says_403(n):
            return True
        if isinstance(n, ast.Raise) and n.exc:
            name, said = _name(n.exc), set()
        elif isinstance(n, ast.Call):
            name, said = _name(n), {value(a) for a in (*n.args[:1], *(k.value for k in n.keywords if k.arg in status))}
        else:
            return False
        return bool(said & {403, "FORBIDDEN"} or FORBIDS.fullmatch(name)
                    or asked and (said & {404, "NOT_FOUND"} or NOT_THERE.fullmatch(name)))

    def words(n: ast.AST) -> bool:
        return isinstance(n, ast.JoinedStr) or isinstance(n, ast.Constant) and " " in str(n.value)

    class Unlogged(ast.NodeTransformer):
        def visit_Expr(self, n: ast.Expr) -> ast.Expr | None:
            return None if LOGS.match(ast.unparse(n)) else n

    body = Unlogged().visit(copy.deepcopy(node)).body
    last = max((i for i, part in enumerate(body) if any(map(refuses, ast.walk(part)))), default=-1)
    if last < 0:
        return ""
    for n in [n for part in body for n in ast.walk(part) if refuses(n)]:
        call = n.exc if isinstance(n, ast.Raise) else n.value if isinstance(n, ast.Return) else n
        if isinstance(call, ast.Call):
            call.args = [a for a in call.args if not words(a)]
            call.keywords = [k for k in call.keywords if not words(k.value)]
    return "\n".join(map(ast.unparse, (*node.decorator_list, node.args, *body[:last + 1])))


def _gatekeepers(node: ast.Assign) -> str:
    """Of MIDDLEWARE, the entries that decide who gets in, in their order (a rule file's own, and Django's), then the
    others of this repository, in none: what one of those does is its own."""
    def decides(entry: ast.expr) -> bool:
        name = getattr(entry, "value", None)
        return not isinstance(name, str) or name.startswith(("django.contrib.auth", "django.middleware.csrf")) or (
            is_rule_file(name.rpartition(".")[0].replace(".", "/") + ".py"))

    entries = getattr(node.value, "elts", [node.value])
    return "\n".join([ast.unparse(e) for e in entries if decides(e)] + sorted(
        e.value for e in entries if not decides(e) and e.value.startswith("apps.")))


def _is_weak(gate: str) -> bool:
    """Of a gate as `rules_in` writes it, a route's or a tool's (whose kind of write follows its labels). A view that
    is no route and declares none is not looked at."""
    if gate.startswith(UNREAD) or "auth=None" in gate:
        return True
    if not gate or gate.startswith("auth="):  # a new router asks for a sign-in; its routes have their own gates
        return False
    labels = set(re.findall(r"'([\w.-]+)'", gate.partition(")")[0]))
    return labels <= WEAK_GATES or "anonymous" in labels


def routes_in(source: str) -> dict[str, dict[str, str]]:
    """`get /x/{}` -> its views and their gates, for every route a file declares: two routers may share a path."""
    tree, found = _parsed(source), {}
    bound = _bound(tree)
    for node in ast.walk(tree):
        for d in _routes(node) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ():
            how = d.func.attr
            args = [*d.args, *(k.value for k in d.keywords if k.arg == "path")]
            methods = [how]
            if how == "api_operation":
                methods = [str(getattr(m, "value", m)).lower() for m in getattr(args.pop(0) if args else None, "elts", ())]
            for method in methods if args else ():
                route = f"{method} {re.sub(r'{[^}]*}', '{}', ast.unparse(args[0]))}"
                found.setdefault(route, {})[node.name] = _gate(node, bound)
    return found


def _yaml(path: str, source: str) -> dict:
    """A workflow or a CloudFormation template, whose own tags (`!Ref X`) are read as `{"!Ref": "X"}`."""
    import yaml  # noqa: PLC0415 — only for a change to one

    class Loader(yaml.SafeLoader):
        pass

    def tagged(loader, tag, node):
        read = getattr(loader, f"construct_{node.id}")
        return {f"!{tag}": read(node) if node.id == "scalar" else read(node, deep=True)}

    Loader.add_multi_constructor("!", tagged)
    try:
        return yaml.load(source, Loader) or {}  # noqa: S506 — a SafeLoader
    except yaml.YAMLError as exc:
        raise SystemExit(f"{path} does not parse, so its access rules cannot be compared: {exc}") from None


def _deployed_rules(path: str, source: str) -> dict[str, str]:
    """The settings a template gives a container, however they are written, the security groups its machines wear, and each
    resource that is a role, a permission or a security group's rules or carries a policy; with the parameters, conditions and mappings it names."""
    template, found = _yaml(path, source), {}
    parameters = template.get("Parameters") or {}
    chosen = {name: value for part in ("Conditions", "Mappings") for name, value in (template.get(part) or {}).items()}

    def said(value: object) -> str:
        return json.dumps(_plain(value), sort_keys=True, default=str)

    def add(name: str, value: object) -> None:
        code, more = said(value), True
        named: dict[str, object] = {}
        while more:  # a condition names others
            more = {c: chosen[c] for c in sorted(chosen.keys() - named.keys()) if f'"{c}"' in code}
            named |= more
            code += said(more) if more else ""
        defaults = {p: (parameters[p] or {}).get("Default") for p in sorted(parameters) if re.search(rf"\b{p}\b", code)}
        found[name] = found.get(name, "") + code + (json.dumps(defaults, default=str) if defaults else "")

    for value in _mappings(template):
        if re.fullmatch(SETTING, str(value.get("Name"))):
            add(value["Name"], value)
    for name, resource in (template.get("Resources") or {}).items():
        properties = resource.get("Properties")
        for value in _mappings(properties):
            for key in filter(WEARS.fullmatch, map(str, value)):
                add(key, value[key])
        if re.match(r"AWS::IAM::|.*::Permission$", str(resource.get("Type"))) or re.search(
                r'Statement\\*":', json.dumps(resource, default=str)):
            tags = (properties or {}).get("Tags")  # a tag decides nothing, unless a condition asks for it by its key
            keys = [t["Key"] for t in _mappings(tags) if "Key" in t]
            if isinstance(tags, list) and not any(not isinstance(k, str) or f"Tag/{k}" in source for k in keys):
                resource = {**resource, "Properties": {k: v for k, v in properties.items() if k != "Tags"}}
            add(name, resource)
        elif str(resource.get("Type")).startswith(("AWS::EC2::SecurityGroup", "AWS::EC2::PrefixList")):
            add(name, {**resource, "Properties": _plain(properties, GROUP_WORDS)})
    return found


def _mappings(value: object) -> Iterator[dict]:
    """Every mapping in a template's value, itself first."""
    if isinstance(value, dict):
        yield value
    for inner in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        yield from _mappings(inner)


def _plain(value: object, but: tuple[str, ...] = ()) -> object:
    """A template's value with text for keys, which YAML also reads as numbers and dates, and without some of them."""
    if isinstance(value, dict):
        return {str(k): _plain(v, but) for k, v in value.items() if k not in but}
    return [_plain(v, but) for v in value] if isinstance(value, list) else value


def _workflow_rules(source: str) -> dict[str, str]:
    """The job that runs this check, and the required one: what makes the check count. All of the job but which other
    jobs it waits for."""
    flow = _yaml(WORKFLOW, source)
    jobs = flow.get("jobs") or {}
    runs = {name for name, job in jobs.items()
            if any("scripts/access_review.py" in str(s.get("run", "")) for s in job.get("steps", ()))}
    found = {}
    for name in runs:
        found[f"CI job {name}"] = json.dumps([
            *(flow.get(k) for k in (True, "on", "defaults", "env")),  # YAML reads a bare `on` as true
            {k: v for k, v in jobs[name].items() if k != "needs"}])
    for name, job in jobs.items():
        if job.get("name") == REQUIRED_CHECK:
            found[f"CI job {name}"] = found.get(f"CI job {name}", "") + json.dumps(
                [sorted(runs & {name, *job.get("needs", ())}), job.get("if"), job.get("continue-on-error")])
    return found


def _parsed(source: str) -> ast.Module:
    return ast.parse(source.removeprefix("\ufeff"))


def rules_in(path: str, source: str) -> dict[str, str]:
    """name -> code of every access rule in one file, a route's gate as `@gate of <view>`."""
    if path == WORKFLOW:
        return _workflow_rules(source)
    if path == EDITED:
        flow = _yaml(path, source)
        return {f"CI job {name}": json.dumps([{str(k): v for k, v in flow.items() if k != "jobs"}, job])
                for name, job in (flow.get("jobs") or {}).items()}
    if DEPLOYED.fullmatch(path):
        return _deployed_rules(path, source)
    if path == IMAGE:
        return dict(re.findall(rf"\b({SETTING})[=\s]+(\S+)", re.sub(r"^\s*#.*", "", source, flags=re.M)))
    if SHADOWS.fullmatch(path):
        return {"(imported in place of another module)": source} if source else {}
    settings = bool(SETTINGS_FILE.fullmatch(path))
    listed = is_rule_file(path)
    names = RULE_FILES.get(path, EVERYTHING)
    whole = listed and names is EVERYTHING
    found: dict[str, str] = {}

    def add(name: str, code: str) -> None:  # a name defined twice (a property's setter) counts twice
        found[name] = found.get(name, "") + code

    def is_rule(name: str) -> bool:
        if settings:
            return bool(re.match(rf"(?:{SETTING})\b", name))
        return bool(RULE_NAME.fullmatch(name)) or (
            listed and (whole or name in names or bool(CONSTANT.fullmatch(name))))

    def assigned(name: str, node: ast.Assign | ast.AnnAssign | ast.AugAssign, prefix: str, top: bool) -> None:
        if (path, name) == TOOL_GATES and isinstance(node.value, ast.Dict):
            for tool, gate in zip(node.value.keys, node.value.values, strict=True):
                add(f"@gate of tool {getattr(tool, 'value', tool)}", ast.unparse(gate))
        elif top and not prefix and (is_rule(name) or name.endswith(".auth")):
            add(name, _gatekeepers(node) if settings and name == "MIDDLEWARE" else ast.unparse(node))
        elif isinstance(node.value, ast.Call) and _name(node.value).endswith(("Router", "NinjaAPI")):
            auth = [ast.unparse(k.value) for k in node.value.keywords if k.arg == "auth"]
            add(f"@gate of router {prefix}{name}", f"auth={auth[0] if auth else 'unset'}")

    def visit(body: list[ast.stmt], prefix: str, top: bool) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(f"@gate of {prefix}{node.name}", _gate(node, bound))
                # A route's view is judged by its gate, unless its name says that its body decides.
                judged = whole or not _routes(node) or re.match(r"_*(?:may|can)_", node.name)
                if is_rule(node.name) and judged and (top or RULE_NAME.fullmatch(node.name)):
                    add(prefix + node.name, ast.unparse(node))
                else:
                    if top and _app_code(path) and not _routes(node) and (refusal := _refusal(node)):
                        add(prefix + node.name, refusal)
                    visit(node.body, f"{prefix}{node.name}.", False)
            elif isinstance(node, ast.ClassDef):
                visit(node.body, f"{prefix}{node.name}.", top)
                if whole and top:
                    rest = [n for n in node.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
                    add(f"class {prefix}{node.name}", "\n".join(
                        ast.unparse(n) for n in (*node.decorator_list, *node.bases, *node.keywords, *rest)
                        if not _is_words(n)))
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names if whole else ():
                    add(f"import {a.asname or a.name}", f"{getattr(node, 'module', '')}.{a.name}")
                for a in node.names if settings else ():
                    if is_rule(a.asname or a.name):
                        add(a.asname or a.name, f"{getattr(node, 'module', '')}.{a.name}")
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                for name, one in _assigned(node):
                    assigned(name, one, prefix, top)
            elif settings and isinstance(node, ast.Expr) and is_rule(ast.unparse(node)):  # `MIDDLEWARE.insert(…)`
                add(re.match(r"\w+", ast.unparse(node))[0], ast.unparse(node))
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and _name(node.value) == "add_router" and any(
                    k.arg == "auth" for k in node.value.keywords):
                add("auth of add_router", ast.unparse(node))
            elif whole and top and not prefix and not _is_words(node):
                add(f"({type(node).__name__.lower()})", ast.unparse(node))
            else:  # under an `if`, a `try`, a `with`
                for inner in ("body", "orelse", "finalbody"):
                    visit(getattr(node, inner, None) or [], prefix, top)
                for handler in getattr(node, "handlers", ()):
                    visit(handler.body, prefix, top)

    try:
        tree = _parsed(source)
    except (SyntaxError, ValueError) as exc:
        raise SystemExit(f"{path} does not parse, so its access rules cannot be compared: {exc}") from None
    bound = _bound(tree)
    visit(_without_words(tree).body, "", True)
    return found


def _is_words(node: ast.stmt) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)


def _app_code(path: str) -> bool:
    parts = path.split("/")
    return (parts[0] == "apps" and path.endswith(".py") and not {"tests", "migrations", "management"} & set(parts)
            and not parts[-1].startswith("test_"))


def is_rule_file(path: str) -> bool:
    return path in RULE_FILES or (_app_code(path) and any(
        path.endswith(f"/{n}") or f"/{n.removesuffix('.py')}/" in path for n in RULE_FILE_NAMES))


def looked_at(path: str) -> bool:
    return is_rule_file(path) or _app_code(path) or path in (WORKFLOW, EDITED, IMAGE) or any(
        p.fullmatch(path) for p in (SETTINGS_FILE, DEPLOYED, SHADOWS))


def changed(files: list[str], before: Callable[[str], str], after: Callable[[str], str]) -> dict[str, str]:
    """`path: rule` -> its code now ("" once gone), for every access rule these files add, alter or remove."""
    now: dict[tuple[str, str], str] = {}
    gone: dict[tuple[str, str], str] = {}  # its code before
    gates_gone: dict[str, set[str]] = {}
    gates_new: dict[tuple[str, str], str] = {}
    #: app and route -> the gates it had, for a route whose view is now another one, here or elsewhere in its app
    routes_were: dict[tuple[str, str], set[str]] = {}
    routes_now: list[tuple[str, str, str, str]] = []
    new: set[tuple[str, str]] = set()
    for path in sorted({f for f in files if looked_at(f)}):
        old, here = rules_in(path, before(path)), rules_in(path, after(path))
        if _app_code(path):
            app, had, has = path.split("/")[1], routes_in(before(path)), routes_in(after(path))
            for route in had:
                for view in had[route].keys() - has.get(route, {}).keys():
                    routes_were.setdefault((app, route), set()).add(had[route][view])
            routes_now += [(path, route, view, has[route][view]) for route in has
                           for view in has[route].keys() - had.get(route, {}).keys()]
        for name in old.keys() | here.keys():
            if old.get(name) == here.get(name):
                continue
            if name.startswith("@gate of ") and not (old.get(name) and name in here):
                # A new route's own gate moves no rule (tests/test_every_route_declares_its_gate.py), unless it is
                # weak, or is an old route's, altered as it moved.
                if old.get(name):
                    gates_gone.setdefault(name, set()).add(old[name])
                elif name in here:
                    gates_new[path, name] = here[name]
                continue
            if name.startswith("import ") and not (name in old and name in here):
                continue  # what a rule does with a new name is a change to the rule
            if name not in here:
                gone[path, name] = old[name]
                continue
            now[path, name] = here[name]
            if name not in old:
                new.add((path, name))
    #: a view -> the gates of the routes it now serves in place of another
    took_over: dict[tuple[str, str], set[str]] = {}
    #: app and path -> the gates of the routes gone from it that no route of the same method took over
    left: dict[tuple[str, str], set[str]] = {}
    for app, route in routes_were.keys() - {(path.split("/")[1], route) for path, route, _, _ in routes_now}:
        left.setdefault((app, route.partition(" ")[2]), set()).update(routes_were[app, route])
    for path, route, view, gate in routes_now:
        by_path = left.get((path.split("/")[1], route.partition(" ")[2]), set())
        if by_path - {gate} and (path.split("/")[1], route) not in routes_were:
            now[path, f"@gate of {view}"] = gate
        were = routes_were.get((path.split("/")[1], route), set())
        took_over.setdefault((path, view), set()).update(were)
        if were and gate not in were:
            now[path, f"@gate of {view}"] = gate
    for (path, name), gate in gates_new.items():
        was = gates_gone.get(name, set())
        known = was or took_over.get((path, name.rpartition(".")[2].removeprefix("@gate of ")))
        if (was and gate not in was) or (not known and _is_weak(gate)):
            now[path, name] = gate
    # A rule that only moved to another file is no change to it.
    for (path, name), code in list(gone.items()):
        for to in sorted(new):
            if to[1] == name and now.get(to) == code:
                del now[to], gone[path, name]
                break
    return {f"{path}: {name}": code for (path, name), code in sorted({**now, **dict.fromkeys(gone, "")}.items())}


def fingerprint(rules: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(rules.items())).encode()).hexdigest()[:12]


# ── git ─────────────────────────────────────────────────────────────────────────


def _git(*args: str, ok_missing: bool = False) -> str:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    if out.returncode and not ok_missing:
        raise SystemExit(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout if not out.returncode else ""


def between(base: str, head: str) -> dict[str, str]:
    files = _git("-c", "core.quotePath=false", "diff", "--name-only", "--no-renames", base, head).splitlines()
    return changed(files, lambda p: _git("show", f"{base}:{p}", ok_missing=True),
                   lambda p: _git("show", f"{head}:{p}", ok_missing=True))


def compare(base: str, head: str) -> dict[str, str]:
    """What `head` changed since it left `base`."""
    return between(_git("merge-base", base, head).strip(), head)


# ── the review ──────────────────────────────────────────────────────────────────


COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
#: What a reader of the text does not take as said: a comment, and a block of code.
UNSEEN = re.compile(rf"{COMMENT.pattern}|^[ \t]*(`{{3,}}(?=[^`\n]*$)|~{{3,}}).*?(?:^[ \t]*\1[`~]*[ \t]*$|\Z)", re.M | re.S)


def section(body: str, unseen: re.Pattern = UNSEEN) -> list[str]:
    """The review's part of the pull request's text, up to the next heading as high as its own; one per section."""
    text = unseen.sub("", body.replace("\r\n", "\n")).replace("**", "")
    return [m[2] for m in re.finditer(rf"^(#+)\s*{HEADING}\W*?$(.*?)(?=^(?!\1#)#+\s|\Z)", text, re.M | re.S | re.I)]


#: Whether the change widens access, in the review: `Widens access: no: <why>`, `Widens access: yes: <who gains what> <link>`.
WIDENS = "Widens access:"
WIDENS_BLANK = "<no: why nobody gains anything, or yes: who gains what, and a link to the owner's yes>"
_ID = r"(?=[\w-]*\d)\w[\w-]*"
#: Where a yes can be read: the approval, the task or the chat it was given in on canopy, or a comment or review on this repo.
YES_LINK = re.compile(
    rf"(?<![\w/=?&#%.-])(?:https://canopy\.dimagi\.com/(?:approvals|ide|sessions|w/[\w-]+/(?:approvals|tasks|sessions|chat))/{_ID}"
    r"/?(?![\w/%-]|\.\w|\.\.[\w/])|https://github\.com/(?i:dimagi-internal/canopy-web)/(?:pull|issues)/[1-9]\d*"
    r"(?:#(?:issuecomment-|pullrequestreview-|discussion_r)|/(?:files|changes|commits)(?:/[0-9a-f]+)?#r)\d+(?!\w))")
#: One line that answers, whatever marks and bullet it wears; and a line that ends the answer above it. A link's address
#: (`[x]: …`) answers nothing: no reader sees it.
ANSWER = re.compile(r"^(?! {0,3}\[[^\]]*\]:)(?:[^\w\n]|_|\d+[.)]\s|\[x\])*Widens[^\S\n]+access[\s*_`]*[:：?]", re.I)
_NEXT = re.compile(r"\s*(?:$|#|(?:[-*+]|\d+[.)])\s)|\W*(?:Tried|Gap|Reviewed by|Fingerprint)\W*:", re.I)
#: What follows `no:` or `yes:` and was never filled in.
_UNFILLED = (r"\W*(?:(?:TODO|TBD|TBC|FIXME)\b|(?:pending|unknown)\s*(?:$|[:.;])|pending (?:the|an?|review|approval)\b|"
             r"to be (?:written|done|decided|determined|confirmed|checked|filled)\b|"
             r"not (?:yet )?(?:sure|known|checked|reviewed)\b(?!\s+\w+\s+(?:is|are|stay|lose)\b)|unsure\b|maybe\b|I don.?t know\b|"
             r"(?:why nobody gains|who gains what)\b)|.*\b(?:TODO|TBD|FIXME)(?: later)?\W*$|.*\bnot sure\W*$")
#: And what is no reason after `no:`, or takes the `no` back.
NO_REASON = re.compile(rf"{_UNFILLED}|except\b(?! for\b)|(?:nope|nah|none|no|same|idem|nobody|nothing|because)\W*$|"
                       r"yes(?:\s|\s*[:,])|.*(?:[.;!\n]\s*|\b(?:actually|but) )yes\b(?![-/]\w)", re.I | re.S)
#: The same after `yes:`.
NO_GAINER = re.compile(rf"{_UNFILLED}|\W*(?:no|nobody|no one|none)\s*(?:$|[:,.;]|gains?\b)", re.I | re.S)
#: `no` said as a sentence, which is its own reason unless somebody is taken out of it: `Nobody gains anything`.
NOBODY_GAINS = re.compile(
    r"(?:(?:nobody|no[ -]one|nothing|no \w+)\s+(?:(?:will|can|may)\s+)?(?:gains?|gets?|reads?|sees?|do)\b(?! to\b)|"
    r"no (?:change|new access|widening)\b)"
    r"(?!.*(?:\b(?:except|apart from|other than|besides|unless|not sure)\b|(?<!,) but\b|\bbut \w+ gains?\b))", re.I | re.S)
#: All that a bullet with the link to the yes may say besides, for it is not read as an attempt: whose yes, and where.
_SAYS_YES = re.compile(r"(?:\W|\b(?:approv(?:ed|al|es)|yes|ok|okay|agreed|consent|see|link|here|given|said|confirmed|signed|off|pr|owner|owners|the|a|his|her|their|its|"
                       r"in|on|at|by|from|of|to|this|that|is|was|it|chat|task|comment|session|review|thread|s)\b|(?-i:\b(?!Ask|Gap|Hole|Leak|Untested|Open|Todo|TODO|Skipped|Pending)[A-Z]\w+)|\d)*+", re.I)
#: What makes the lines around the link an attempt or a gap instead.
_NO_YES = re.compile(r"\b(?:gaps?|holes?|open|untested|unfixed|skipped|tried|refused|not?|never|TODO|Reviewed by|Fingerprint)\b|n.t\b|→|->|=>", re.I)
#: An answer that tells of these is no answer only.
_TELLS_A_GAP = re.compile(r"\bTried:|(?<!closes a )(?<!closes the )\b(?:gaps?|holes?|leaks?|untested|still open|TODO)\b", re.I)
#: The template's own `<…>`: left in a line, that line was not filled in.
BLANKS = ("<a fresh agent that did not write the change>", "<one way round the rule, as whom>",
          "<what came back>", "<another>", "<how, and the test that holds it>")
#: How an outcome starts when nobody tried: in its label, or in what "came back".
UNDONE = re.compile(r"^\W*(pending|skipped|un(tested|tried)|expected to|(I )?expect|would|should|did(n.t| not)|"
                    r"haven.t|n/a|to be|"
                    r"could not|probabl[ey]|presumabl[ey]|assumed|by reading|"
                    r"not (yet|run|tried|tested|checked|attempted))\b|"
                    r"\b(TODO|TBD|by inspection|in theory|(is|was)n.t (executed|verified)|not (executed|verified)|"
                    r"no tests? (was|were) run)\b", re.I)
#: The same, said anywhere in an attempt.
NOT_RUN = re.compile(r"\b(nobody|no[ -]one|none of us)( \w+){0,2} (ran|run|tried|tested|checked|attempted)\b|"
                     r"(n.t|\b(never|without))( \w+)? (tried|tested|attempted|trying|testing|running (it|this))\b|"
                     r"\b(I|we|this|it)( \w+)?( |(?=n.t))(n.t|never)( \w+)? (run|ran|try|test)\b", re.I)
NOBODY = re.compile(r"^[^a-z]*$|^\W*[<\[]|"
                    r"^\W*(TODO|TBD|n/?a|none|nobody|no one|not|pending|me|myself|self|I|the same|same|"
                    r"TBC|to be|unknown|someone|awaiting|the PR author|(the )?(author|writer))(\W|$)|\((the )?author\b", re.I)
_BULLET = r"(?:[-*+]|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?"
ITEM = re.compile(rf"^(?:[ ]{{0,3}}{_BULLET}(?=\W*Tried:)|{_BULLET}(?!\W*(?:Fingerprint|Reviewed by):))", re.M | re.I)

#: An attempt: (what was tried, `refused` or `gap`, what its label adds, what came back). The shape asked for, and the
#: ways people write the same: no colon after `Tried`, or another mark after the outcome. A refusal written so starts
#: with the status that came back: more words than that could say the opposite, or that nobody ran it. One arrow
#: only: what came before a second is an outcome too.
_TOLD = (re.compile(r"Tried:(.+?)(?:→|->|=>)\W*(refused|gap)\b([^:]{0,40}):(.+)$", re.I),
         re.compile(r"Tried:?\s(?![–—-])((?:(?!→|->|=>).)+)(?:→|->|=>)\W*(refused)\b()(\W*(?:with )?4\d\d\b(?!\W*\?).*)$", re.I),
         re.compile(r"Tried:?\s(?![–—-])((?:(?!→|->|=>).)+)(?:→|->|=>)\W*(gap)\b()(\s*[:,;(–—-].+)$", re.I))
_STATUS = re.compile(r"\W*4\d\d\b(?!\W*\?)")


def _told(line: str) -> tuple[str, str, str, str] | None:
    """What an attempt's line says, or None when it says no outcome."""
    parts = next((found.groups() for shape in _TOLD if (found := shape.match(line))), None)
    if parts is None or len(parts[0].strip()) < 15:
        return None
    return parts if len(re.sub(r"\W", "", parts[3])) >= 6 or _STATUS.match(parts[3]) else None


def called(rule: str) -> str:
    """What an attempt calls a changed rule: its own name, or its file's for an import or a bare statement."""
    path, _, name = rule.partition(": ")
    own = "" if name.startswith(("import ", "(")) else name.partition("[")[0].rpartition(" ")[2].rpartition(".")[2]
    return re.match(r"[\w-]*", own)[0] or path.rpartition("/")[2]


def to_name(rules: dict[str, str]) -> list[tuple[str, ...]]:
    """What one attempt says for each changed rule: its name, and where that changed in two files, as much of the
    file's path as tells them apart."""
    files: dict[str, set[str]] = {}
    for rule in rules:
        files.setdefault(called(rule), set()).add(rule.partition(": ")[0])

    def tail(path: str, others: set[str]) -> str:
        parts = path.split("/")
        tails = ("/".join(parts[-n:]) for n in range(1, len(parts) + 1))
        return next((t for t in tails if not any(f"/{o}".endswith(f"/{t}") for o in others)), path)

    return sorted((name, *([tail(p, paths - {p})] if len(paths) > 1 else [])) for name, paths in files.items() for p in paths)


def _names(attempt: str, name: str) -> bool:
    return bool(re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", attempt))


def _alike(one: str, other: str) -> bool:
    """The same words, but for one."""
    a, b = (set(re.findall(r"\w+", t.lower())) for t in (one, other))
    return max(len(a - b), len(b - a)) <= 1


def _is_a_test(name: str) -> bool:
    return bool(_git("grep", "-lE", rf"def {name}\b", "--", "*.py", ok_missing=True))


def _links_a_yes(text: str) -> bool:
    """Whether a reader sees a link to the owner's yes: not in a link's hidden address or a tag, nor inside another address."""
    seen = re.sub(r"(?m)^ {0,3}\[[^\]\n]*\]:.*$", "", text)
    seen = re.sub(r"\[([^\]\[\n]{0,300})\]\(([^()\s]{0,500})[^()\n]{0,300}\)", lambda m: f" {m[2]} " if m[1].strip() else " ", seen)
    seen = re.sub(r"<(?!https?://)[^<>]*>|(?<!\w)[*_`]+|[*_`]+(?!\w)", " ", seen)
    return any(YES_LINK.match(seen, m.start()) for m in re.finditer(r"(?<![\w/=?&#%.-])https?://[^\s<>\"'\])]+", seen))


def _only_says_yes(below: str, bullet: bool) -> bool:
    besides = re.sub(r"https?://[^\s)>]+", " ", below)
    return bool(_SAYS_YES.fullmatch(besides) if bullet else not _NO_YES.search(besides))


def _answers(text: str) -> list[str]:
    """What the review says of who gains access, each with the lines that carry it on."""
    return [said for said, _ in _answers_and_below(text)]


def _answers_and_below(text: str) -> list[tuple[str, str]]:
    """Each answer, and the owner's yes linked right below it: on a bullet of its own, or after a blank line."""
    lines, out, at = text.split("\n"), [], 0

    def carried_on(at: int) -> int:
        while at < len(lines) and not _NEXT.match(lines[at]) and not ANSWER.match(lines[at]):
            at += 1
        return at

    while at < len(lines):
        if not (found := ANSWER.match(lines[at])):
            at += 1
            continue
        end = carried_on(at + 1)
        said, at = "\n".join([lines[at][found.end():], *lines[at + 1:end]]), end
        while end < len(lines) and not lines[end].strip():
            end += 1
        below, bullet = "", None
        if end < len(lines) and not ANSWER.match(lines[end]) and not lines[end].startswith("#"):
            below = "\n".join(lines[end:carried_on(end + 1)])
            bullet = re.match(rf"\s*{_BULLET}", below)
            below = below[bullet.end():] if bullet else below
        out.append((said, below if _links_a_yes(below) and _only_says_yes(below, bool(bullet)) else ""))
    return out


def _items(text: str) -> list[str]:
    return [" ".join(re.split(r"\n\n|\n#", item)[0].split()) for item in ITEM.split(text)[1:]]


def _is_open(line: str) -> bool:
    return not any(map(_is_a_test, re.findall(r"\btest_\w+", line)))


def _widening(text: str) -> list[str]:
    """What is missing from what the review says of who gains access."""
    said = _answers_and_below(text)
    plain = re.sub(r"[*_`]", "", said[0][0]).strip() if len(said) == 1 else ""
    if NOBODY_GAINS.match(plain):
        plain = f"no: {plain}"
    answer = re.match(r"(yes|no(?:ne(?=\s*[:,.;(–—-]))?)\b(?:\s*[:,.;!(–—-]|\s+(?:because|since|(?=it\b))|$)(.*)", plain, re.I | re.S)
    if answer is None or re.search(r"Widens\s+access\s*[:：?]\s*(?:yes|no)\b", plain, re.I):
        return [f"the review does not say whether the change widens access: one line, `{WIDENS} no: <why nobody gains "
                f"anything>` or `{WIDENS} yes: <who gains what>, <link to the owner's yes>`"]
    words = re.sub(r"https?://\S+|<[^<>]*>|\bn/?a\b|&\w+;|\W", "", answer[2])
    if answer[1].lower() != "yes":
        why = answer[2].strip()
        return [] if len(words) >= 4 and not NO_REASON.match(why) else [f"`{WIDENS} no` does not say why it does not"]
    return ([] if any(map(_links_a_yes, said[0])) else [
        "it widens access and does not link the owner's yes. Get it before the merge, since the next deploy ships "
        "whatever is on main, and link the canopy approval, task or chat, or the comment on this repo, that holds it, on the answer's own line"
    ]) + ([] if len(words) >= 4 and not NO_GAINER.match(answer[2].strip()) else [f"`{WIDENS} yes` does not say who gains what"])


def problems(body: str, rules: dict[str, str]) -> list[str]:
    """What is missing from the review; nothing when it holds."""
    if not rules:
        return []
    found = section(body)
    if len(found) != 1:
        return [f"the pull request's text has {len(found) or 'no'} `## {HEADING}` section{'s' if found else ''}"
                + (": keep the one of the rules as they are now" if found else "")]
    text, out, mark = found[0], [], fingerprint(rules)
    given = re.search(r"^\W*Fingerprint:\W*([0-9a-f]+)", text, re.M | re.I)
    if given is None:
        out.append(f"the review names no `Fingerprint:`. The rules as they are now: {mark}")
    elif given[1].lower() != mark:
        out.append(f"the review is of an earlier version: it names {given[1]}, and the rules are now "
                   f"{mark}. Try them again as they are now, then name that")
    who = re.search(r"^\W*Reviewed by:(.*)$", text, re.M | re.I)
    if who is None or len(who[1].strip()) < 3 or NOBODY.search(who[1]) or any(b in who[1] for b in BLANKS):
        out.append("`Reviewed by:` does not say who, other than the author, tried to get round the rule")
    out += _widening(text)
    tried: list[str] = []
    items = _items(text)
    # A block of code proves no attempt, but a gap told in one is still a gap.
    out += [f"a gap is still open, in a block of code: {line[:120]}" for whole in section(body, COMMENT)
            for line in _items(whole) if line not in items and re.search(r"\bgap\b[^:]{0,40}:", line, re.I) and _is_open(line)]
    yes_below = {" ".join(below.split()) for said, below in _answers_and_below(text) if re.match(r"[\s*_`]*yes\b", said, re.I)}
    for line in items:
        if line in yes_below:
            continue  # the owner's yes, on a bullet of its own
        parts = _told(line)
        said = f"{line[:120]}"
        if ANSWER.match(line) and not _TELLS_A_GAP.search(line) and not NOT_RUN.search(line):
            continue  # who gains access, given a bullet: no attempt, unless it tells of one
        if parts is None:
            out.append(f"this line is not `- Tried: <what> → refused: <what came back>` (or `→ gap: …`): {said}")
        elif any(b in line for b in BLANKS):
            out.append(f"this line is still the template's: {said}")
        elif parts[1].lower() == "refused" and (
                UNDONE.search(parts[2]) or UNDONE.search(parts[3]) or NOT_RUN.search(line)):
            out.append(f"this attempt was not done: try it, and say what came back: {said}")
        elif parts[1].lower() == "gap" and _is_open(line):
            files = [f for f in re.findall(r"[\w/.-]*\btest_\w+\.py\b", line) if (ROOT / f).is_file()]
            names = [n for f in files for n in re.findall(r"^ *(?:async )?def (test_\w+)", (ROOT / f).read_text(), re.M)]
            out.append((f"a gap names a test file, {files[0]}, where the name of the test function that holds the fix is wanted"
                        f"{': ' + ', '.join(names) if 0 < len(names) <= 10 else ''}" if files else
                        "a gap is still open: fix it, and name the test function in this repo that holds it")
                       + f" (`→ gap: …; fixed: …, test_…`): {said}")
        elif not any(_alike(parts[0], t) for t in tried):
            tried.append(parts[0])
    if len(tried) < ATTEMPTS:
        out.append(f"it lists {len(tried)} way(s) tried to get round the rule; "
                   f"at least {ATTEMPTS} different ones are needed (by more than a word)")
    unnamed = [" in ".join(names) for names in to_name(rules) if not any(all(_names(t, n) for n in names) for t in tried)]
    if unnamed:
        out.append(f"no attempt names {', '.join(unnamed)}: say in its `Tried:` part what was tried against each "
                   "changed rule, by its name")
    return out


def template(rules: dict[str, str]) -> str:
    return "\n".join((
        f"## {HEADING}", f"Fingerprint: {fingerprint(rules)}",
        "Reviewed by: <a fresh agent that did not write the change>", f"{WIDENS} {WIDENS_BLANK}",
        *["- Tried: <one way round the rule, as whom> → refused: <what came back>"] * (ATTEMPTS - 1),
        "- Tried: <another> → gap: <what came back>; fixed: <how, and the test that holds it>"))


def how(rules: dict[str, str], again: str = "") -> str:
    return f"""
What to do, before this merges:
  1. Have a fresh agent, one that did not write the change, try to get round the rules listed above on this
     branch: every other route, tool or socket that writes or reads the same thing; an empty, null or missing
     value; a person with the next role down; an agent acting for someone who may not; a row in another
     workspace. It tries them against the code (a test or a local server), never production.
  2. Fix what it finds, with a test for each gap. That moves the fingerprint: run this script again.
  3. Put this in the pull request's text, filled in, at least {ATTEMPTS} different attempts, which between them name
     {', '.join(' in '.join(names) for names in to_name(rules))}.
     If anybody or any agent gains something they could not read or do before, say `{WIDENS} yes: …` and link the
     owner's yes, given before the merge. If nobody does, `{WIDENS} no: …` and why; no yes is needed.
     This repo is public: name the kind of gap, never a working exploit or a person.

{template(rules)}

  4. Check that text first, on the branch: `uv run --extra dev python scripts/access_review.py --body <file>`.
     {again or "Then push."}
"""


# ── CI ──────────────────────────────────────────────────────────────────────────


#: Seconds one question to GitHub may hang, and the waits between the three times it is asked. Two questions are asked,
#: so a GitHub that hangs costs a queue entry 80 seconds at most, and those behind it as much.
HANGS, WAITS = 10, (3, 7, 0)


class Unknown(SystemExit):
    """What GitHub was asked could not be learned."""


def _on_one_line(text: str, most: int = 300) -> str:
    """Words of a commit, or of a tool, for a line of the job's log: GitHub obeys a line that starts with `::`, and turns
    `%0A` in such a line into a new one."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:most].replace("%", "%25")


def _pull_request_now(number: int) -> dict:
    """The pull request as it is now. Never what the run's event says of it: that is from when the run began, so a
    review taken out since would still count. When GitHub does not answer, the check fails."""
    for wait in WAITS:
        try:
            out = subprocess.run(["gh", "api", f"repos/{os.environ.get('GITHUB_REPOSITORY', '')}/pulls/{number}"],
                                 capture_output=True, text=True, encoding="utf-8", timeout=HANGS, check=True).stdout
            found = json.loads(out)
            now = {"body": found["body"] or "", "branch": found["head"]["ref"],
                   "repo": found["head"]["repo"] and found["head"]["repo"]["full_name"]}  # none: a fork that was deleted
            if not (isinstance(now["body"], str) and isinstance(now["branch"], str) and isinstance(now["repo"], str | None)):
                raise ValueError("not a pull request")
            return now
        except (OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError) as exc:
            print(f"GitHub did not give the pull request's text ({type(exc).__name__}).")
            time.sleep(wait)
    raise Unknown("::error::GitHub does not say what the pull request's text is now, so whether its changed access "
                  "rules were reviewed is unknown. Run this job again.")


def _newest_commit(number: str, now: dict) -> str:
    """The newest commit of the pull request's branch, fetched. Read from the branch: what GitHub shows of the pull
    request, `refs/pull/<n>/head` too, follows a push later, and that delay is how the queue came to miss one. A branch
    that is gone takes no more pushes, so what GitHub shows is the newest then."""
    mine = now["repo"] == os.environ.get("GITHUB_REPOSITORY")
    where = "origin" if mine else f"https://github.com/{now['repo']}.git"
    said = ""
    for wait in WAITS:
        until = time.monotonic() + HANGS
        try:
            for source in ([(where, f"refs/heads/{now['branch']}")] if now["repo"] else []) + [("origin", f"refs/pull/{number}/head")]:
                got = subprocess.run(["git", "fetch", "--quiet", *source], cwd=ROOT, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=max(0.1, until - time.monotonic()), env={**os.environ, "LC_ALL": "C"})
                if not got.returncode:
                    return _git("rev-parse", "FETCH_HEAD").strip()
                said = _on_one_line(got.stderr)
                if "couldn't find remote ref" not in said:
                    break
        except (OSError, subprocess.SubprocessError) as exc:
            said = type(exc).__name__
        print(f"GitHub did not give the pull request's branch ({said}).")
        time.sleep(wait)
    raise Unknown(f"::error::GitHub does not give the pull request's branch ({said}), so whether its newest commit is what is "
                  "queued is unknown. Queue it again.")


def _report(rules: dict[str, str]) -> None:
    print(f"This change adds or alters {len(rules)} access rule(s) (fingerprint {fingerprint(rules)}):")
    for name, code in rules.items():
        print(f"  {name}{'' if code else ' (removed, or refuses nobody now)'}")


def in_ci(event: dict) -> int:
    rules = compare("HEAD^1", event["pull_request"]["head"]["sha"])
    if not rules:
        print("No access rule is added or altered.")
        return 0
    return _judge(rules, _pull_request_now(event["pull_request"]["number"])["body"],
                  "Then put it in the pull request's text: the check reads it again by itself.")


def in_the_queue(event: dict) -> int:
    """Whether the entry this run is for holds its pull request's newest commit, and the same question of its review.
    One squashed commit on the entry (or the main) in front of it. That one has a run of its own, which must pass too
    before either merges (the ruleset's ALLGREEN), so only this run's own pull request is asked about."""
    queued = between("HEAD^1", "HEAD")
    ref = event["merge_group"]["head_ref"]
    try:
        number = re.search(r"/pr-(\d+)-[0-9a-f]+$", ref)
        if number is None:
            raise Unknown(f"::error::{ref} names no pull request, so neither its newest commit nor its review can be read.")
        now = _pull_request_now(int(number[1]))
        head = _newest_commit(number[1], now)
        _is_queued(head, number[1])
    except Unknown as why:
        if queued:
            raise
        # Held back, nothing could merge until GitHub answers, nor could what repairs this check. The loss is rare.
        print(f"::warning::It is not known whether this holds the pull request's newest commit. It changes no access rule, "
              f"so it is let through: see that main has that commit. {str(why).removeprefix('::error::')}")
        return 0
    if not queued:
        print("It holds the pull request's newest commit. No access rule is added or altered.")
        return 0
    # Of the pull request's own commits, as its review was: on top of another change to the same rule the
    # fingerprint would be one that nobody could have written down.
    rules = compare("HEAD^1", head)
    if unasked := sorted(queued.keys() - rules.keys()):
        print("::error::What is queued changes access rules that the pull request's newest commit does not, so no review "
              "of them was asked for. Bring its branch up to date with main, and queue it again.")
        print("\n".join(f"  {name}" for name in unasked))
        return 1
    return _judge(rules, now["body"],
                  "Then put it in the pull request's text, and queue it again.")


def _is_queued(head: str, number: str) -> None:
    """Stops unless what is queued is `head`, the pull request's newest commit, merged onto what is in front of it.
    By what they hold: GitHub squashes a pull request in the queue and records nowhere which commit it took. So a newest commit
    that changes nothing here (main merged into the branch) passes, for nothing is lost without it."""
    merged = subprocess.run(["git", "merge-tree", "--write-tree", "--name-only", "HEAD^1", head], cwd=ROOT,
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    if merged.returncode == 1:
        raise SystemExit(f"::error::The pull request's newest commit, {head}, does not merge onto what is in front of it "
                         f"in the queue: {_on_one_line(merged.stderr + merged.stdout, 500)}. Bring its branch up to date with "
                         "main (merge main into it, or rebase it) and queue it again: that settles it, once what is in "
                         "front of it has merged.")
    if merged.returncode:
        raise Unknown(f"::error::git could not merge the pull request's newest commit, {head}, so whether it is what is queued "
                      f"is unknown: {_on_one_line(merged.stderr)}")
    if merged.stdout.split("\n")[0] != _git("rev-parse", "HEAD^{tree}").strip():
        title = _on_one_line(subprocess.run(["git", "log", "-1", "--format=%s", head], cwd=ROOT, capture_output=True, text=True,
                                            encoding="utf-8", errors="replace").stdout)
        raise SystemExit(f"::error::The queue was about to merge pull request #{number} without its newest commit, {head} "
                         f"({title}), so queue it again: `gh pr merge {number} --auto`.")


def _judge(rules: dict[str, str], body: str, again: str) -> int:
    _report(rules)
    wrong = problems(body, rules)
    if not wrong:
        print("The review made before the merge is of these rules as they are now.")
        return 0
    print("::error::This pull request changes an access rule, and what its text says of that is missing something.")
    print("\n".join(f"  - {w}" for w in wrong))
    print(how(rules, again))
    return 1


def history(n: int, ref: str) -> int:
    commits = _git("log", "--first-parent", f"-{n}", "--format=%h %s", ref).splitlines()
    stopped = 0
    for line in commits:
        sha, _, title = line.partition(" ")
        rules = between(f"{sha}^", sha)
        if rules:
            stopped += 1
            print(f"{sha} {title}\n    " + "\n    ".join(rules))
    print(f"{stopped} of {len(commits)} would have needed a review")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--body", type=Path, help="a file with the pull request's text, to check before pushing")
    parser.add_argument("--history", type=int, metavar="N", help="which of the last N changes on --base it would stop")
    args = parser.parse_args(argv)
    if args.history:
        return history(args.history, args.base)
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    ask = {"pull_request": in_ci, "merge_group": in_the_queue}.get(event)
    if ask:
        return ask(json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8")))
    if event:
        print(f"Nothing to check on {event}: the pull request passed this before it could get here.")
        return 0
    rules = compare(args.base, "HEAD")
    if not rules:
        print("No access rule is added or altered (committed work only).")
        return 0
    _report(rules)
    if args.body is None:
        print(how(rules))
        return 0
    wrong = problems(args.body.read_text(encoding="utf-8"), rules)
    print("\n".join(f"  - {w}" for w in wrong) or "The review holds.")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
