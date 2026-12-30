"""Single NinjaAPI instance for the /api/ namespace.

All v2 routers register against this. Routers live in
`apps/<app>/api.py` and are imported below.
"""
from __future__ import annotations

import copy
import inspect
import logging
import re

from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import DataError
from django.http import Http404, HttpRequest, HttpResponse
from django.http.multipartparser import MultiPartParserError
from ninja import NinjaAPI
from ninja.errors import AuthenticationError, HttpError, ValidationError

from apps.api.route_gates import gate

from . import nearest
from .auth import session_auth
from .errors import (
    TYPE_AUTH,
    TYPE_INTERNAL,
    TYPE_NOT_FOUND,
    TYPE_PAYLOAD_TOO_LARGE,
    TYPE_VALIDATION,
    UNSTORABLE_DETAIL,
    UNSTORABLE_TITLE,
    Problem,
    ProblemError,
    status_title,
)
from .renderers import JsonRenderer
from .openapi_doc import correct as correct_openapi

logger = logging.getLogger(__name__)


class CanopyNinjaAPI(NinjaAPI):
    """NinjaAPI whose operationIds are the view's own name.

    Ninja's default is ``<module>_<function>`` (``apps_agents_api_list_agents``).
    The operationId is also the MCP tool's name (``apps/mcp/api_tools.py``), so
    one name now serves the schema, ``generated.ts`` and the MCP surface. A name
    two modules share is qualified by its app (``chat_sessions_send``) so it
    stays unique — and it is the SAME rule for every name, not a hand-kept map.
    """

    def get_openapi_schema(self, *, path_prefix=None, path_params=None):
        """Ninja's document with `openapi_doc`'s corrections: no NUL in request text, refusals as problem+json.

        Built once per process and handed out as a deep copy, so a caller may change its copy."""
        return _fresh_copy(self.shared_openapi_schema(path_prefix=path_prefix, path_params=path_params))

    def shared_openapi_schema(self, *, path_prefix=None, path_params=None):
        """The memoized document itself — READ-ONLY; `get_openapi_schema` is the copy to change.

        Building it is ~2.5 s of pydantic JSON-schema work, and nothing in it changes once
        the routes are registered (all at import, `apps/api/urls.py`): `/api/openapi.json`,
        the MCP tool list (`apps/mcp/api_tools.py`) and the REST tool-route check all read
        the same document. The key holds what the document does depend on — the path
        prefix, which follows the script prefix and URLconf (`FORCE_SCRIPT_NAME`) — and the
        number of registered operations. Ninja refuses a router added once the URLs are
        built; the count rebuilds the document if an operation is added to one anyway."""
        if path_prefix is None:
            path_prefix = self.get_root_path(path_params or {})
        key = (path_prefix, self._operation_count())
        memo = self.__dict__.setdefault("_openapi_memo", {})
        if key not in memo:
            memo[key] = correct_openapi(super().get_openapi_schema(path_prefix=path_prefix))
        return memo[key]

    def _operation_count(self) -> int:
        """Operations registered so far — the memo's guard against a route added after it was built."""
        return sum(
            len(path_view.operations)
            for bound in self._get_bound_routers()
            for path_view in bound.path_operations.values()
        )

    def get_openapi_operation_id(self, operation) -> str:
        name = operation.view_func.__name__
        if name in self._shared_view_names():
            return f"{_app_label(operation.view_func.__module__)}_{name}"
        return name

    def _shared_view_names(self) -> frozenset[str]:
        cached = getattr(self, "_shared_names_cache", None)
        if cached is not None:
            return cached
        modules: dict[str, set[str]] = {}
        for bound in self._get_bound_routers():
            for path_view in bound.path_operations.values():
                for op in path_view.operations:
                    fn = op.view_func
                    modules.setdefault(fn.__name__, set()).add(fn.__module__)
        shared = frozenset(n for n, mods in modules.items() if len(mods) > 1)
        self._shared_names_cache = shared
        return shared

    def explicit_operation_ids(self) -> dict:
        """Unwrapped view function -> the ``operation_id=`` its route spells out."""
        cached = getattr(self, "_explicit_ids_cache", None)
        if cached is not None:
            return cached
        explicit = {
            inspect.unwrap(op.view_func): op.operation_id
            for bound in self._get_bound_routers()
            for path_view in bound.path_operations.values()
            for op in path_view.operations
            if op.operation_id
        }
        self._explicit_ids_cache = explicit
        return explicit


_SCALARS = (str, int, float, bool, type(None))


def _fresh_copy(node):
    """`copy.deepcopy` of the OpenAPI document, ~10x faster: its dicts and lists are rebuilt (a
    dict subclass — Ninja's `OpenAPISchema`, `SecuritySchema` — keeps its class), its scalars are
    immutable and shared, and anything else is deep-copied."""
    if type(node) is dict:
        return {k: _fresh_copy(v) for k, v in node.items()}
    if type(node) is list:
        return [_fresh_copy(v) for v in node]
    if isinstance(node, _SCALARS):
        return node
    if isinstance(node, dict):
        out = copy.copy(node)
        for k, v in node.items():
            out[k] = _fresh_copy(v)
        return out
    return copy.deepcopy(node)


def _app_label(module: str) -> str:
    """``apps.canopy_sessions.contact_api`` → ``canopy_sessions_contact``.

    A module that moved apps keeps the label it was published under by naming it
    in ``OPERATION_LABEL`` — an operationId is an MCP tool name and a
    ``generated.ts`` key, so moving code must not rename it."""
    import sys

    pinned = getattr(sys.modules.get(module), "OPERATION_LABEL", None)
    if pinned:
        return pinned
    parts = module.split(".")
    if parts[0] == "apps":
        parts = parts[1:]
    if parts and parts[-1] == "api":
        parts = parts[:-1]
    return "_".join(p.removesuffix("_api") for p in parts)


api = CanopyNinjaAPI(
    title="canopy-web API",
    version="2.0.0",
    description=(
        "Pydantic-typed API surface for canopy-web. "
        "Replaces the legacy /api/ DRF endpoints. "
        "Errors are RFC 7807 application/problem+json."
    ),
    urls_namespace="api_v2",
    renderer=JsonRenderer(),
    docs_url=None,  # Scalar is mounted separately in config/urls.py
    openapi_url="/openapi.json",
)
nearest.names_routes_of(api)

# Every route is wrapped by the settings audit (`apps/events/audit.py`): a no-op
# except on the routes declared `@gate(..., setting=True)`, where the change and its
# `SettingChange` row commit together. Registered here, before any router is
# added, so it reaches every route — and so every entry point (web UI, CLI,
# script, MCP tool) through the one place they all pass.
from apps.brain import lineage as _brain_lineage  # noqa: E402
from apps.events import audit as _audit  # noqa: E402


def _operation_id_of(func) -> str:
    """A route's operationId — its explicit `operation_id=`, else the rule `CanopyNinjaAPI` uses.
    Handed to the audit, which records the operation without importing this module."""
    explicit = api.explicit_operation_ids().get(inspect.unwrap(func))
    if explicit:
        return explicit
    name = func.__name__
    if name in api._shared_view_names():
        return f"{_app_label(func.__module__)}_{name}"
    return name


_audit.register_operation_id(_operation_id_of)
api.add_decorator(_audit.audited)
# What a learning run's turn makes through any route is recorded against the sessions it read (apps/brain/lineage.py).
api.add_decorator(_brain_lineage.capturing)


def _problem_response(request: HttpRequest, problem: Problem, members: dict | None = None) -> HttpResponse:
    # Extension members sit beside the standard ones and never replace them.
    body = {**(members or {}), **problem.model_dump(exclude_none=True)}
    response = HttpResponse(
        content=JsonRenderer().render(request, body, response_status=problem.status),
        status=problem.status,
        content_type="application/problem+json",
    )
    return response


@api.exception_handler(ProblemError)
def _on_problem_error(request: HttpRequest, exc: ProblemError) -> HttpResponse:
    problem = Problem(
        type=exc.problem_type,
        title=exc.problem_title,
        status=exc.status_code,
        detail=exc.problem_detail,
        instance=request.path,
        extras=exc.problem_extras,
    )
    request.refusal = exc.problem_type
    response = _problem_response(request, problem, getattr(exc, "problem_members", None))
    for name, value in (getattr(exc, "problem_headers", None) or {}).items():
        response[name] = value
    return response


#: A part of a refused field's address that is a field name, not something the caller typed.
_FIELD_NAME = re.compile(r"^[a-z][a-z_]{0,39}$")


def _refused_fields(errors) -> str:
    """Which fields failed and how (`health.checks:too_long`), for the log: names of our
    own fields and pydantic's error types, never what was sent."""
    out = []
    for error in list(errors or [])[:5]:
        where = [str(p) if _FIELD_NAME.match(str(p)) else "<x>" for p in error.get("loc") or ()]
        out.append(f"{'.'.join(where[2:] or where)}:{error.get('type', '')}")
    return " ".join(out)


@api.exception_handler(ValidationError)
def _on_validation_error(request: HttpRequest, exc: ValidationError) -> HttpResponse:
    request.refusal = _refused_fields(exc.errors)
    problem = Problem(
        type=TYPE_VALIDATION,
        title="Request validation failed",
        status=422,
        detail="One or more fields failed validation.",
        instance=request.path,
        extras={"errors": exc.errors},
    )
    return _problem_response(request, problem)


@api.exception_handler(AuthenticationError)
def _on_auth_error(request: HttpRequest, exc: AuthenticationError) -> HttpResponse:
    problem = Problem(
        type=TYPE_AUTH,
        title="Authentication required",
        status=401,
        detail="This endpoint requires an authenticated session.",
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.exception_handler(HttpError)
def _on_http_error(request: HttpRequest, exc: HttpError) -> HttpResponse:
    """Bare HttpError (raised from handlers using ninja's shortcut) → problem+json.

    `type: about:blank`, so `title` is the status's reason phrase (stable per
    type, RFC 7807 §4.2) and the message raised is the `detail`."""
    problem = Problem(
        type="about:blank",
        title=status_title(exc.status_code),
        status=exc.status_code,
        detail=str(exc) or None,
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.exception_handler(Http404)
def _on_http404(request: HttpRequest, exc: Http404) -> HttpResponse:
    """Django Http404 (from get_object_or_404) → problem+json."""
    problem = Problem(
        type=TYPE_NOT_FOUND,
        title="Not found",
        status=404,
        detail=str(exc) if str(exc) else None,
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.exception_handler(RequestDataTooBig)
def _on_too_big(request: HttpRequest, exc: RequestDataTooBig) -> HttpResponse:
    """A body past `DATA_UPLOAD_MAX_MEMORY_SIZE`, found when the payload is parsed: the caller's, not a 500."""
    problem = Problem(
        type=TYPE_PAYLOAD_TOO_LARGE,
        title="Payload too large",
        status=413,
        detail="That is too much to send in one request: at most "
               f"{settings.DATA_UPLOAD_MAX_MEMORY_SIZE:,} bytes. An app's files go in batches "
               "(POST /api/workspace-app-bundles/{workspace}/blobs), each file at most about 1.9 MB.",
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.exception_handler(MultiPartParserError)
def _on_malformed_multipart(request: HttpRequest, exc: MultiPartParserError) -> HttpResponse:
    """A multipart body Django cannot parse (e.g. a `Content-Type` with no boundary): the caller's, not a 500."""
    problem = Problem(
        type="about:blank",
        title=status_title(400),
        status=400,
        detail=f"Malformed multipart body: {exc}",
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.exception_handler(OverflowError)
@api.exception_handler(DataError)
def _on_out_of_range(request: HttpRequest, exc: Exception) -> HttpResponse:
    """A caller's value the database cannot store: a number past int32/int64, or a NUL in text.

    Ninja's `int` is unbounded, so `/members/9223372036854775808/` reaches the
    database, which refuses it (`DataError` on Postgres, `OverflowError` on
    SQLite); Postgres also refuses `\\x00` in text with a `DataError`. That is
    the caller's input, not a server fault."""
    problem = Problem(
        type=TYPE_VALIDATION,
        title=UNSTORABLE_TITLE,
        status=400,
        detail=UNSTORABLE_DETAIL,
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.exception_handler(Exception)
def _on_unhandled(request: HttpRequest, exc: Exception) -> HttpResponse:
    logger.exception("Unhandled exception in v2 handler")
    problem = Problem(
        type=TYPE_INTERNAL,
        title="Internal server error",
        status=500,
        detail="An unexpected error occurred.",
        instance=request.path,
    )
    return _problem_response(request, problem)


@api.get("/_auth_smoke/", auth=session_auth, response={200: dict})
@gate("authenticated")  # internal smoke route
def _auth_smoke(request: HttpRequest) -> dict:
    """Internal smoke route — verifies session auth works."""
    return {"email": getattr(request.user, "email", "")}


from apps.agent_runs.api import router as agent_runs_router  # noqa: E402
from apps.agent_runs.documents import router as agent_run_docs_router  # noqa: E402
from apps.agents.api_a2a import router as a2a_router  # noqa: E402
from apps.brain.api import router as brain_router  # noqa: E402
from apps.brain.api_admin import router as brain_admin_router  # noqa: E402
from apps.brain.api_graph import router as brain_graph_router  # noqa: E402
from apps.brain.api_levels import router as brain_levels_router  # noqa: E402
from apps.brain.api_knowledge import router as brain_knowledge_router  # noqa: E402
from apps.brain.api_groups import router as brain_groups_router  # noqa: E402
from apps.brain.api_manage import router as brain_manage_router  # noqa: E402
from apps.brain.api_project import router as brain_project_router
from apps.brain.api_run import router as brain_run_router  # noqa: E402
from apps.brain.api_state import router as brain_state_router  # noqa: E402
from apps.agent_definitions.api import router as agent_definitions_router  # noqa: E402
from apps.agents.api import router as agents_router  # noqa: E402
from apps.agents.api import turns_router as agent_turns_router  # noqa: E402
from apps.agents.api_board import router as agent_board_router  # noqa: E402
from apps.agents.api_rotation_campaigns import router as rotation_campaigns_router  # noqa: E402
from apps.agents.api_credentials import router as agent_credentials_router  # noqa: E402
from apps.agents.api_github import router as agent_github_router  # noqa: E402
from apps.agents.api_pat_rotation import router as agent_pat_rotation_router  # noqa: E402
from apps.agents.api_machine_login import router as agent_machine_login_router  # noqa: E402
from apps.agents.api_stored_login import router as agent_stored_login_router  # noqa: E402
from apps.agents.api_secret_requests import router as agent_secret_requests_router  # noqa: E402
from apps.agents.api_sender_trust import router as agent_sender_trust_router  # noqa: E402
from apps.agents.api_vault_members import router as agent_vault_members_router  # noqa: E402
from apps.agents.api_vault_zk import router as agent_vault_zk_router  # noqa: E402
from apps.agents.api_vault_mints import router as agent_vault_mints_router  # noqa: E402
from apps.agents.api_readiness import router as agent_readiness_router  # noqa: E402
from apps.agents.api_access_list import defaults_router as agent_defaults_router  # noqa: E402
from apps.agents.api_access_list import router as agent_access_list_router  # noqa: E402
from apps.agents.api_answering import router as agent_answering_router  # noqa: E402
from apps.agents.api_roles import router as agent_roles_router  # noqa: E402
from apps.agents.api_test_people import router as test_people_router  # noqa: E402
from apps.agents.api_routing import router as agent_routing_router  # noqa: E402
from apps.agents.api_turn_mode import router as agent_turn_mode_router  # noqa: E402
from apps.agents.api_skills import router as agent_skills_router  # noqa: E402
from apps.agents.api_vault_keeper import router as vault_keeper_router  # noqa: E402
from apps.agents.api_vaults import router as workspace_vaults_router  # noqa: E402
from apps.agents.api_vault_waits import router as vault_waits_router  # noqa: E402
from apps.agents.api_vault_grants import router as vault_grants_router  # noqa: E402
from apps.agents.api_contributors import router as contributors_router  # noqa: E402
from apps.agents.credentials.oauth_api import oauth_router as google_oauth_router  # noqa: E402
from apps.agents.credentials.oauth_api import router as agent_google_router  # noqa: E402
from apps.agents.api_aws import router as agent_aws_router  # noqa: E402
from apps.agents.api_aws_sealed import keys_router as aws_sealed_keys_router  # noqa: E402
from apps.agents.api_aws_sealed import router as agent_aws_sealed_router  # noqa: E402
from apps.approvals.api_aws_roles import router as agent_aws_roles_router  # noqa: E402
from apps.approvals.api_credential_changes import router as agent_credential_changes_router  # noqa: E402
from apps.approvals.api_test_accounts import router as test_account_adopt_router  # noqa: E402
from apps.agents.api_engagement import router as engagement_router  # noqa: E402
from apps.agents.api_fleet import router as fleet_tasks_router  # noqa: E402
from apps.agents.api_tasks import router as workspace_tasks_router  # noqa: E402
from apps.agents.api_kb import router as kb_router  # noqa: E402
from apps.agents.api_project_files import router as project_files_router  # noqa: E402
from apps.agents.api_specialty_sharing import router as specialty_sharing_router  # noqa: E402
from apps.agents.api_proposals import router as proposals_router  # noqa: E402
from apps.attention.alerts_api import router as alerts_router  # noqa: E402
from apps.attention.api import router as attention_router  # noqa: E402
from apps.agents.api_login_requests import router as agent_login_requests_router  # noqa: E402
from apps.approvals.api_act_as import router as act_as_router  # noqa: E402
from apps.approvals.api_start_at_once import router as start_at_once_router  # noqa: E402
from apps.approvals.api_work_requests import router as work_requests_router  # noqa: E402
from apps.beta_requests.api import router as beta_requests_router  # noqa: E402
from apps.canopy_sessions.api import me_router as my_sessions_router  # noqa: E402
from apps.canopy_sessions.api import router as canopy_sessions_router  # noqa: E402
from apps.canopy_sessions.app_views_api import router as app_views_router  # noqa: E402
from apps.canopy_sessions.lineage_api import router as session_lineage_router  # noqa: E402
from apps.canopy_sessions.own_chat_notes_api import router as own_chat_notes_router  # noqa: E402
from apps.canopy_sessions.pr_watch_api import router as pr_watch_router  # noqa: E402
from apps.canopy_sessions.secrets_api import router as session_secrets_router  # noqa: E402
from apps.agent_tasks.api import router as agent_tasks_router  # noqa: E402
from apps.recipes.api import router as recipes_router  # noqa: E402
from apps.capabilities.api import agents_router as agent_capabilities_router  # noqa: E402
from apps.capabilities.api import router as capabilities_router  # noqa: E402
from apps.capabilities.api import runner_router as capability_keeper_router  # noqa: E402
from apps.common.api import public_router  # noqa: E402
from apps.tokens.api_me import router as me_router  # noqa: E402
from apps.connections.api import agents_router as connections_agents_router  # noqa: E402
from apps.connections.api import me_router as connections_me_router  # noqa: E402
from apps.connections.api import router as connections_router  # noqa: E402
from apps.connections.api import workspaces_router as connection_apps_router  # noqa: E402
from apps.connections.api_runner import router as connections_runner_router  # noqa: E402
from apps.products.runner_errors import router as runner_errors_router  # noqa: E402
from apps.connections.api_salesforce import router as salesforce_router  # noqa: E402
from apps.connections.api_turns import router as connections_turns_router  # noqa: E402
from apps.contacts.api import router as contacts_router
from apps.contacts.contact_api import contact_router, contact_token_router  # noqa: E402
from apps.contacts.hcp_api import router as hcp_router  # noqa: E402
from apps.contacts.hcp_clients_api import router as hcp_clients_router  # noqa: E402
from apps.contacts.hcp_v2_api import router as hcp_v2_router  # noqa: E402
from apps.contacts.people_api import router as people_router  # noqa: E402
from apps.embedding.host_sites_api import host_sites_router  # noqa: E402
from apps.host_grants.api import needs_router as site_needs_router  # noqa: E402
from apps.contacts.member_profile_api import router as member_profile_router  # noqa: E402
from apps.host_grants.api import sites_router  # noqa: E402
from apps.host_grants.runner_attestations_api import router as runner_attestations_router  # noqa: E402
from apps.host_grants.sign_offs_api import router as sign_offs_router  # noqa: E402
from apps.host_grants.sign_offs_api import sites_router as site_sign_offs_router  # noqa: E402
from apps.host_grants.contact_records_api import router as site_contacts_router  # noqa: E402
from apps.host_grants.site_usage_api import router as site_usage_router  # noqa: E402
from apps.capabilities.site_leases import router as site_capability_leases_router  # noqa: E402
from apps.host_grants.sign_offs_api import embed_router as embed_sign_offs_router  # noqa: E402
from apps.host_grants.grants_api import embed_grant_router  # noqa: E402
from apps.host_grants.grants_api import me_router as host_grants_me_router  # noqa: E402
from apps.agents.api_delegated import me_router as delegated_me_router  # noqa: E402
from apps.embedding.embed_api import embed_router
from apps.events.api import router as events_router  # noqa: E402
from apps.events.api import settings_router as events_settings_router  # noqa: E402
from apps.mcp.audit_api import router as mcp_audit_router  # noqa: E402
from apps.feedback.api import router as feedback_router  # noqa: E402
from apps.github_connect.api import router as github_router  # noqa: E402
from apps.harness.api import router as harness_router  # noqa: E402
from apps.harness.api_device_key_requests import router as device_key_requests_router  # noqa: E402
from apps.harness.api_device_keys import router as device_keys_router  # noqa: E402
from apps.harness.api_investigations import router as investigations_router  # noqa: E402
from apps.harness.api_repair_agent import router as repair_agent_router  # noqa: E402
from apps.harness.api_local_turns import local_turns_router, private_runners_router  # noqa: E402
from apps.harness.api_project_opt_in import router as project_opt_in_router  # noqa: E402
from apps.harness.api_runner_invitations import pair_router as runner_pair_by_role_router  # noqa: E402
from apps.harness.api_box_egress import box_egress_router  # noqa: E402
from apps.harness.api_runner_invitations import router as runner_invitations_router  # noqa: E402
from apps.harness.api_runner_account_lists import router as runner_account_lists_router  # noqa: E402
from apps.harness.api_runner_fleets import router as runner_fleets_router  # noqa: E402
from apps.harness.api_runner_pairings import router as runner_pairings_router  # noqa: E402
from apps.harness.api_runner_releases import router as runner_releases_router  # noqa: E402
from apps.harness.api_runner_sessions import router as runner_sessions_router  # noqa: E402
from apps.canopy_sessions.api_coaching import router as coaching_facts_router  # noqa: E402
from apps.harness.api_agent_state import router as agent_state_router  # noqa: E402
from apps.harness.api_schedules import router as schedules_router  # noqa: E402
from apps.harness.api_turn_agent_token import router as turn_agent_token_router  # noqa: E402
from apps.huddles.api import router as huddles_router  # noqa: E402
from apps.huddles.checkins_api import project_router as checkins_project_router  # noqa: E402
from apps.huddles.checkins_api import router as checkins_router  # noqa: E402
from apps.inbound.api import router as inbound_router  # noqa: E402
from apps.issues.api import router as issues_router  # noqa: E402
from apps.mail.api import router as mail_router  # noqa: E402
from apps.mail.product_mail_api import product_router as product_mail_router, router as product_mail_admin_router  # noqa: E402
from apps.oauth_server.api import router as oauth_connected_router  # noqa: E402
from apps.passkeys.api import router as passkeys_router  # noqa: E402
from apps.passkeys.api_vault import router as vault_keyset_router  # noqa: E402
from apps.push.api import router as push_router  # noqa: E402
from apps.approvals.api import router as approvals_router  # noqa: E402
from apps.reviews.api import router as reviews_router  # noqa: E402
from apps.runs.api import router as runs_router  # noqa: E402
from apps.session_sharing.api import router as sessions_router  # noqa: E402
from apps.session_sharing.api import share_router as session_share_router  # noqa: E402
from apps.shareouts.api import router as shareouts_router  # noqa: E402
from apps.dynamic_views.api import router as dynamic_views_router  # noqa: E402
from apps.account_menu.api import router as account_menu_router  # noqa: E402
from apps.local_apps.api import router as local_apps_router  # noqa: E402
from apps.local_apps.api import runner_router as local_apps_runner_router  # noqa: E402
from apps.meetings.api import router as meetings_router  # noqa: E402
from apps.listen.api import router as listen_router  # noqa: E402
from apps.listen.api import runner_router as listen_runner_router  # noqa: E402
from apps.workspace_apps.api import public_router as public_apps_router  # noqa: E402
from apps.workspace_apps.api import router as workspace_apps_router  # noqa: E402
from apps.workspace_apps.api_browser import router as browser_apps_router  # noqa: E402
from apps.workspace_apps.api_email import router as app_email_router  # noqa: E402
from apps.workspace_apps.api_email import stop_router as app_email_stop_router  # noqa: E402
from apps.workspace_apps.api_embed import router as embed_app_router  # noqa: E402
from apps.harness.api_job_access import job_router as job_access_router  # noqa: E402
from apps.harness.api_job_access import runner_router as job_access_runner_router  # noqa: E402
from apps.mail.job_mail_api import router as job_mail_router  # noqa: E402
from apps.workspace_apps.api_jobs import job_router as app_jobs_router  # noqa: E402
from apps.workspace_apps.api_jobs import runner_router as app_jobs_runner_router  # noqa: E402
from apps.slack.api import router as slack_config_router  # noqa: E402
from apps.slack.ingest_api import router as slack_ingests_router  # noqa: E402
from apps.slack.session_api import router as slack_session_router  # noqa: E402
from apps.storyboards.api import router as storyboards_router  # noqa: E402
from apps.system.api import router as system_router  # noqa: E402
from apps.pulse.api import system_router as pulse_system_router  # noqa: E402
from apps.products.api import router as products_router  # noqa: E402
from apps.products.product_api import router as product_api_router  # noqa: E402
from apps.pulse.api import workspace_router as pulse_workspace_router  # noqa: E402
from apps.threads.api import router as threads_router  # noqa: E402
from apps.timeline.api import router as timeline_router  # noqa: E402
from apps.tokens.api import router as tokens_router  # noqa: E402
from apps.walkthroughs.api import router as walkthroughs_router  # noqa: E402
from apps.workspaces.api import router as workspaces_router  # noqa: E402
from apps.workspaces.api_teams import router as teams_router  # noqa: E402
from apps.agents.api_team import router as team_page_router  # noqa: E402
from apps.admission.api import router as admission_rules_router  # noqa: E402
from apps.retention.api import router as retention_router  # noqa: E402
from apps.harness.api_workspace_routing import router as workspace_routing_router  # noqa: E402
from apps.agents.api_workspace_health import router as workspace_health_router  # noqa: E402

api.add_router("/issues", issues_router)
api.add_router("", me_router)
api.add_router("", public_router)
api.add_router("/walkthroughs", walkthroughs_router)
api.add_router("/tokens", tokens_router)
# The MCP clients a person signed in (apps/oauth_server), under /api/tokens/authorized-apps.
api.add_router("/tokens", oauth_connected_router)
# A person's GitHub connection: its own app, still under /api/tokens/github (and
# the `tokens` tag) where its routes and MCP tool names were published.
api.add_router("/tokens", github_router)
api.add_router("/connections", connections_router)  # server-held OAuth connections (Salesforce first)
api.add_router("/salesforce", salesforce_router)  # an agent's own Salesforce tools, inside its run
api.add_router("/me/connections", connections_me_router)  # my CLI's material, lease, write-back — before "/me"
api.add_router("/feedback", feedback_router)
api.add_router("/events", events_router)
api.add_router("/events", mcp_audit_router)  # the MCP call log, read where the event log is
api.add_router("/events", events_settings_router)
api.add_router("/inbound", inbound_router)
api.add_router("/mail", mail_router)
api.add_router("/mail", product_mail_admin_router)  # which products send their own mail from a domain
api.add_router("/product", product_mail_router)  # /api/product/v1/mail: a product sends its own automatic mail
api.add_router("/slack-config", slack_config_router)
api.add_router("/slack-ingests", slack_ingests_router)
api.add_router("/storyboards", storyboards_router)
api.add_router("", beta_requests_router)
api.add_router("/embed", embed_router)
api.add_router("/embed", embed_grant_router)  # the panel's "can read as you · Stop"
api.add_router("", host_grants_me_router)  # /api/me/host-grants/
api.add_router("", delegated_me_router)  # /api/me/delegated-credentials/
# The contact surface. `/api/contact/` is the ONLY prefix a contact token can
# reach — see apps/contacts/contact_api.py and the allowlist in
# apps/common/middleware.py. `/api/auth/contact-token` mints one and is
# unauthenticated because the signed assertion is the credential.
api.add_router("/contact", contact_router)
api.add_router("/auth", contact_token_router)
api.add_router("/reviews", reviews_router)
api.add_router("/ddd", runs_router)
api.add_router("/shareouts", shareouts_router)
api.add_router("/dynamic-views", dynamic_views_router)
api.add_router("", workspace_apps_router)
api.add_router("", app_email_router)
api.add_router("/public-apps", app_email_stop_router)
api.add_router("", public_apps_router)
api.add_router("", app_jobs_router)
api.add_router("", job_access_router)
api.add_router("", job_mail_router)
api.add_router("", embed_app_router)  # /api/embed/app-token: an app page framed on a host site
api.add_router("/browser", browser_apps_router)  # the browser extension's panel: apps for a tab
api.add_router("/local-apps", local_apps_router)
api.add_router("/account-menu", account_menu_router)
api.add_router("/meetings", meetings_router)
api.add_router("/listen", listen_router)
api.add_router("/runner", listen_runner_router)  # /api/runner/listen-sessions/pending, a runner key's read
api.add_router("/harness/runners", local_apps_runner_router)
api.add_router("/harness/runners", app_jobs_runner_router)
api.add_router("/harness/runners", job_access_runner_router)
api.add_router("/sessions", sessions_router)
# Agents are workspace-scoped. Mounted flat (single, clean schema); the canonical
# tenant URL /api/w/{ws}/agents/... is gated + stripped to this flat path by
# apps.api.tenancy.WorkspaceResolveMiddleware, which also sets request.workspace_slug.
# Before the agents router: `…/projects/propose/` must not be read as a project ref.
api.add_router("/agents", agent_stored_login_router)  # uses of agents' stored canopy logins (before /{slug})
api.add_router("/agents", proposals_router)  # proposed projects + backings
api.add_router("/agents", checkins_project_router)  # a project's check-ins + its timeline
# Before the agents router: `POST /stored` must never be read as a slug.
api.add_router("/agents", agent_definitions_router)  # a stored agent's definition
api.add_router("/agents", agents_router)
# The rest of apps/agents' surface, split by subdomain. Mounted in the order the
# routes were written in, which is the order of /api/openapi.json's paths.
api.add_router("/agents", agent_routing_router)
api.add_router("/agents", agent_turn_mode_router)
api.add_router("/agents", agent_access_list_router)
api.add_router("/agents", agent_answering_router)
api.add_router("/workspaces", agent_defaults_router)
api.add_router("/workspaces", agent_roles_router)
# Before test_people_router: its `test-people/{user_id}` would otherwise claim `test-people/adopt`.
api.add_router("/workspaces", test_account_adopt_router)  # adopt an existing account as a test account
api.add_router("/workspaces", test_people_router)  # test people: logins to test a workspace with
api.add_router("/agents", agent_turns_router)
api.add_router("/agents", agent_skills_router)
api.add_router("/agents", agent_board_router)
api.add_router("/agents", agent_credentials_router)
api.add_router("/agents", agent_machine_login_router)  # an agent login a machine signed for
# The rest of an agent's secrets, split out of `api_credentials`. None of these paths can be
# shadowed by `/{slug}/credentials/{name}` or shadow it, so their order among themselves is free.
api.add_router("/agents", agent_vault_zk_router)
api.add_router("/agents", agent_vault_mints_router)
api.add_router("/agents", agent_vault_members_router)
api.add_router("/agents", agent_secret_requests_router)
api.add_router("/agents", agent_sender_trust_router)
api.add_router("/agents", agent_github_router)
api.add_router("/agents", agent_pat_rotation_router)
api.add_router("/agents", connections_agents_router)  # an agent's connections + grants
api.add_router("/agents", agent_readiness_router)
# A2A Agent Card discovery — public in the login middleware; each route
# self-enforces (apps/agents/api_a2a.py).
api.add_router("/a2a", a2a_router)
api.add_router("/agents", agent_runs_router)  # unified run lifecycle under the agents namespace
api.add_router("/agent-runs", agent_run_docs_router)  # run documents (DDD runs), cross-agent
api.add_router("/agents", agent_google_router)  # start the Google mailbox mint
api.add_router("/agents", agent_aws_router)  # at most an hour of a named AWS role (labs-read, labs-readwrite, labs-config)
api.add_router("/agents", agent_aws_sealed_router)  # an agent's sealed AWS credentials, for its machine to open
api.add_router("/aws", aws_sealed_keys_router)  # the role keys canopy-web carries sealed (superusers)
api.add_router("/agents", agent_aws_roles_router)  # ask a person for a fenced AWS role; the grant aws-credentials reads
api.add_router("/agents", agent_credential_changes_router)  # ask a vault manager to change the agent's own vault
# The mint's callback is NOT agent-scoped: Google requires every redirect URI
# to be registered exactly, so one fixed path serves the whole fleet and the
# agent rides in signed state. A per-agent URI would mean a console edit per
# new agent — the barrier this feature exists to remove.
api.add_router("/oauth", google_oauth_router)
api.add_router("/agents", schedules_router)  # recurring turns, under the agents namespace
api.add_router("/agents", agent_state_router)  # one JSON document an agent backs up here
api.add_router("/coaching", coaching_facts_router)  # a coach's analytics facts, from its running turn
api.add_router("/agents", contributors_router)  # ideas + contributor pages on a project (hal T69)
api.add_router("/agents", agent_capabilities_router)  # what an agent declares it can lease
api.add_router("/capabilities", capabilities_router)  # grants + leases (cloud capabilities)
api.add_router("/agent-tasks", agent_tasks_router)  # call an agent inline, get a structured result
api.add_router("/recipes", recipes_router)  # recipes: a one-shot prompt, its versions and scored runs
api.add_router("/passkeys", passkeys_router)  # a person's passkeys + the step-up
api.add_router("/vault", vault_keyset_router)  # a person's zero-knowledge vault key
# Fleet-wide task and project lists (/api/tasks/, /api/projects/) — the
# per-agent filters across every agent the caller can see.
api.add_router("", fleet_tasks_router)
# One task by key, bulk edits, relations, Triage, labels, saved views, task
# settings, a project's milestones and updates. After the lists: `/tasks/count/`
# must not be read as a key.
api.add_router("", workspace_tasks_router)
api.add_router("", kb_router)
api.add_router("", project_files_router)  # a project's files (its git repository)
api.add_router("", specialty_sharing_router)  # use of a specialty, given to others
api.add_router("/workspaces", workspaces_router)
api.add_router("/workspaces", teams_router)  # /{slug}/teams: the closed spaces inside a workspace
api.add_router("/workspaces", team_page_router)  # /{team}/team: one team, its people, agents and machines
api.add_router("/workspaces", retention_router)  # /{slug}/retention… (workspace settings, served by the retention app)
api.add_router("/workspaces", admission_rules_router)  # /{slug}/admission-… (served by the admission app)
api.add_router("/workspaces", workspace_routing_router)  # /{slug}/runner-topology, /runner-order (harness)
api.add_router("/workspaces", repair_agent_router)  # /{slug}/repair-agent (harness)
api.add_router("/workspaces", workspace_health_router)  # /{slug}/health…, /agent-topology (agents)
# Tenant-admin surface, same prefix and shape as members/invites (apps/tokens).
api.add_router("/workspaces", host_sites_router)
api.add_router("/workspaces", connection_apps_router)  # a workspace's OAuth clients for connections
api.add_router("/workspaces", site_needs_router)
api.add_router("/workspaces", pulse_workspace_router)  # /{slug}/pulse: the workspace week by week
api.add_router("/workspaces", member_profile_router)  # one member's page, by the caller's role
api.add_router("/sites", sites_router)
api.add_router("/sites/sign-offs", site_sign_offs_router)
api.add_router("/sites/runner-attestations", runner_attestations_router)
api.add_router("/sites/contacts", site_contacts_router)
api.add_router("/sites/usage", site_usage_router)
api.add_router("/sites/capability-leases", site_capability_leases_router)
api.add_router("/sign-offs", sign_offs_router)
api.add_router("/embed/sign-offs", embed_sign_offs_router)  # the same, decided in the site's frame
api.add_router("/timeline", timeline_router)
api.add_router("/system", system_router)
api.add_router("/system", pulse_system_router)  # /pulse: every organisation, superusers only
api.add_router("/crypto", rotation_campaigns_router)  # rotation campaigns, the downgrade guard's condition
api.add_router("/share", session_share_router)
# Pairing invitations (a new cloud box pairs by its instance role, no PAT).
# Before the harness router: its `/runners/{runner_id}` would shadow
# `/runners/pair-by-role`.
api.add_router("/harness/runner-invitations", runner_invitations_router)
api.add_router("/harness/runner-fleets", runner_fleets_router)
api.add_router("/harness/runner-account-lists", runner_account_lists_router)
api.add_router("/harness/runners/pair-by-role", runner_pair_by_role_router)
api.add_router("/harness/runners/box-egress", box_egress_router)
# A laptop box pairs by browser, and its installers and updates (runner installers).
api.add_router("/harness/runner-pairings", runner_pairings_router)
api.add_router("/harness/runner-releases", runner_releases_router)
# A turn-scoped agent login.
api.add_router("/harness/runners", turn_agent_token_router)

# Direct use: a person's private runner and the turns its sessions open.
api.add_router("/harness/local-turns", local_turns_router)
api.add_router("/private-runners", private_runners_router)
api.add_router("", workspace_vaults_router)  # workspace vaults: /workspaces/{slug}/vaults, /vaults/{id}
api.add_router("", vault_waits_router)  # /vault-waits: whose changed vault key waits on a person
api.add_router("", vault_grants_router)  # /vault-grants: every vault I manage with someone waiting
api.add_router("/harness", vault_keeper_router)  # the keeper's calls, under the runner's own path
api.add_router("/harness", capability_keeper_router)  # … and its slot-secret calls
api.add_router("/harness", connections_turns_router)  # a turn's agent connections and their material
api.add_router("/harness", runner_errors_router)  # a runner's errors, for canopy as a product (apps/products)
api.add_router("/harness", connections_runner_router)  # a box's refresh lease and write-back (apps/connections)
api.add_router("/harness", harness_router)
api.add_router("/me/canopy-projects", project_opt_in_router)
# What the fleet's debugger agent reads and closes (apps/harness/auto_debug.py).
api.add_router("/harness/failure-investigations", investigations_router)
# Canopy Vault: hardware-bound runner keys behind the DPoP device proof.
api.add_router("/runner-device-keys", device_keys_router)
api.add_router("/runner-sessions", runner_sessions_router)
api.add_router("/runner-device-key-requests", device_key_requests_router)
api.add_router("/huddles", huddles_router)
api.add_router("/me/attention", attention_router)
api.add_router("/me/agent-login-requests", agent_login_requests_router)
api.add_router("/me/act-as-requests", act_as_router)  # an agent acting as its turn's person
api.add_router("/me/work-requests", work_requests_router)  # an agent asking its person to hand work to another agent
api.add_router("/me/start-at-once", start_at_once_router)  # which agents may skip that ask while you talk to them
api.add_router("/me/alerts", alerts_router)
api.add_router("/engagement", engagement_router)  # what people do with projects + huddles
# Project check-ins across projects, and their runs (apps/huddles/checkins.py).
api.add_router("/checkins", checkins_router)
# The two work-group run routes an un-updated engine still calls — one release only.
api.add_router("/threads", threads_router)
api.add_router("/push", push_router)
api.add_router("/approvals", approvals_router)
# A session's Slack thread (share / detach / new-thread) — Slack's own routes, at
# the session paths they always had. Mounted first: fixed `/slack/...` paths.
api.add_router("/canopy-sessions", slack_session_router)
api.add_router("/canopy-sessions", session_lineage_router)
api.add_router("/canopy-sessions", pr_watch_router)
api.add_router("/canopy-sessions", own_chat_notes_router)
api.add_router("/canopy-sessions", canopy_sessions_router)
api.add_router("/me", my_sessions_router)
# MCP Apps: a rendered View's browser plumbing (apps/mcp_apps_host/mcp_apps_views.py).
api.add_router("/canopy-sessions", app_views_router)
api.add_router("/session-secrets", session_secrets_router)
api.add_router("/contacts", contacts_router)
api.add_router("/people", people_router)  # fleet brain v1
api.add_router("", brain_run_router)  # /api/brain/run/…: the two tools of a learning run
api.add_router("", brain_admin_router)  # /api/brain/…: capabilities, reporting lines, outputs
api.add_router("", brain_project_router)  # /api/brain/workspaces/…/learning/: is a project set up for learning
api.add_router("", brain_groups_router)  # /api/brain/workspaces/…/groups/: projects learned from together
api.add_router("", brain_graph_router)  # /api/workspaces/{slug}/graph: how work, people and projects relate
api.add_router("", brain_state_router)  # /api/brain/state: the brain as it stands, for the /brain page
api.add_router("", brain_levels_router)  # /api/brain/levels: how Brain is doing at each level, for its managers
api.add_router("", products_router)  # /api/products/*: products, their areas and area usage; /api/me/page-views
api.add_router("/product", product_api_router)  # /api/product/v1/*: a product's own API, with its ProductKey only
api.add_router("", brain_knowledge_router)  # /api/brain/knowledge/*: what canopy knows, fact by fact, as you may see it
api.add_router("", brain_manage_router)  # /api/brain/learning-reads, /learners/…: a workspace manages its learning
api.add_router("", brain_router)  # /api/me/learning/: a person's consent to canopy learning
api.add_router("/hcp", hcp_router)  # Human Context Protocol v1 over the people brain
api.add_router("/hcp/v2", hcp_v2_router)  # Human Context Protocol v2: canopy's model, the governance plane
api.add_router("/hcp-admin", hcp_clients_router)  # the HCP service's client registry (superusers)
