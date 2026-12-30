"""Bearer-token authentication middleware.

If the incoming request carries `Authorization: Bearer <raw>` and
`request.user` isn't already authenticated, look the PAT up and stamp
the resolved user onto the request. Downstream middleware
(`LoginRequiredMiddleware`) + Ninja's `DjangoSessionAuth` then see a
real authenticated user, identical to a session-cookie flow.

Three token types resolve here, and only two of them produce a `request.user`.
A `ContactToken` names somebody with no canopy account — it sets
`request.contact` and deliberately leaves the request anonymous, so nothing
written for users can be handed one by accident. See `ContactToken`'s docstring.

A conversation's caller token (`cct_…`) signs in as the person who asked, on the
routes canopy's MCP server serves as tools and no others — see
`_authenticate_caller_token`.

CSRF: Bearer-authenticated requests are stateless and not vulnerable to
cross-site forgery, but Django's `CsrfViewMiddleware` doesn't know that
— it only short-circuits on session cookies. We set
`request._dont_enforce_csrf_checks = True` so unsafe-method PAT
callers don't get a 403.

Ordering matters in `config/settings.MIDDLEWARE`:
  1. `django.contrib.sessions.middleware.SessionMiddleware`
  2. `django.contrib.auth.middleware.AuthenticationMiddleware`
  3. **`apps.tokens.middleware.BearerTokenAuthMiddleware`**  ← here
  4. `apps.common.middleware.LoginRequiredMiddleware`
"""
from __future__ import annotations

import logging
from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

from apps.common.views_debug import is_minted
from apps.tokens import kinds, stored_login
from apps.tokens.models import stamp_last_used

logger = logging.getLogger(__name__)


class BearerTokenAuthMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        refused = self._authenticate(request)
        if refused is not None:
            return refused
        if request.META.get("HTTP_X_CANOPY_ON_BEHALF_OF"):
            from apps.harness import turn_asker  # noqa: PLC0415 — only a request sending X-Canopy-On-Behalf-Of pays for it, like the file's other route-specific imports

            if turn_asker.of(getattr(request, "user", None)) is None:
                # Only a turn's own login may act on someone's behalf (checked above);
                # anything else asking to must hear no, not be quietly judged as itself.
                from apps.api.errors import problem_response  # noqa: PLC0415 — only a request sending X-Canopy-On-Behalf-Of pays for it, like the file's other route-specific imports

                return problem_response(403, detail=(
                    "X-Canopy-On-Behalf-Of refused: acting on someone's behalf needs the "
                    "login canopy-web issued for their turn"))
        response = self.get_response(request)
        grant = getattr(request, "act_as_grant", None)
        if grant is not None and not getattr(request, "via_mcp", False) and act_as_call_log is not None:
            # Every REST request an act-as token makes is a row in the call log, as every
            # MCP call already is ("<agent> as <person>"). An MCP call is logged by the tool.
            try:
                act_as_call_log(request, grant, getattr(response, "status_code", 0))
            except Exception:  # noqa: BLE001 — the log must not undo the request
                logger.exception("act-as: could not log a REST call")
        # An agent's STORED login (not a turn's or session's own) is a fallback under
        # review: every use, REST or MCP tool call, is recorded. Never refuses, never raises.
        stored_login.note_request(request, response)
        return response

    @staticmethod
    def _authenticate(request: HttpRequest) -> HttpResponse | None:
        mcp = _authenticate_mcp_call(request)
        if mcp is not None:
            return mcp if isinstance(mcp, HttpResponse) else None
        header = request.META.get("HTTP_AUTHORIZATION", "")
        raw = header[len("Bearer "):].strip() if header.startswith("Bearer ") else ""
        if not raw:
            return

        user = getattr(request, "user", None)
        already_signed_in = user is not None and getattr(user, "is_authenticated", False)

        from apps.harness import act_as, caller_tokens  # noqa: PLC0415 — the bearer route's per-kind imports stay inside it, like the file's others

        if raw.startswith(act_as.PREFIX):
            # An act-as-you token: the person, under the permission they approved with
            # their passkey. A browser session already signed in keeps its identity.
            return None if already_signed_in else _authenticate_act_as_token(request, raw)
        if raw.startswith(caller_tokens.PREFIX):
            # A session that already signed this request in keeps its identity.
            return None if already_signed_in else _authenticate_caller_token(request, raw)

        # One resolver for every entry point (apps/tokens/principal.py). A session that
        # already signed this request in keeps its identity, so a PAT is not
        # even looked up then; a delegated token still is (its site is stamped).
        from apps.tokens import principal as P
        from apps.tokens.models import client_label

        kinds = P.ALL_KINDS - {P.PAT} if already_signed_in else P.ALL_KINDS
        found = P.resolve_bearer(raw, accept=kinds, client=client_label(
            request.META.get("HTTP_USER_AGENT", ""), request.META.get("HTTP_X_CANOPY_CLIENT", "")),
            stored_login_may_trade=True)
        if (found is not None and found.kind == P.PAT and stored_login.must_trade(found.token.pk)
                and not stored_login.is_trade(request)):
            from apps.api.errors import problem_response  # noqa: PLC0415 — only a refusal pays for it, like the file's others

            refused = problem_response(403, title="Machine signature required", detail=stored_login.REFUSED)
            stored_login.note_refusal(request, found, refused)
            return refused

        # A runner's own credential (apps/harness/models.RunnerAccessToken), bought
        # with its device key: it signs in as the runner's owner but opens only the
        # runner protocol (apps/harness/runner_auth.reaches) — refused here, before
        # any view, everywhere else.
        from apps.harness.models import RunnerAccessToken

        if raw.startswith(RunnerAccessToken.PREFIX):
            from apps.api.errors import problem_response
            from apps.harness import runner_auth

            if found is None:
                return problem_response(401, detail="runner token is not valid (expired, or its "
                                                    "device key was revoked)")
            rtok = found.token
            if not runner_auth.reaches(request.method, request.path_info, rtok.runner_id,
                                       private=rtok.runner.private,
                                       computer=rtok.runner.kind == rtok.runner.COMPUTER):
                return problem_response(403, detail="a runner token opens the runner protocol only")
            stamp_last_used(RunnerAccessToken, rtok)
            request.user = found.user
            request.runner_token = rtok
            request.auth_method = found.auth_method
            request.auth_credential = found.credential
            request._dont_enforce_csrf_checks = True
            return _apply_acting_cap(request)

        # An HCP service access token (apps/contacts/hcp_oauth.py): an app canopy
        # does not operate, acting under ONE person's grant. It is no canopy user,
        # so `request.user` stays anonymous, and it opens /api/hcp/v1/ and nothing
        # else — refused here, before any view, everywhere else.
        from apps.contacts import hcp_oauth

        if raw.startswith(hcp_oauth.ACCESS_PREFIX):
            from apps.api.errors import problem_response

            if found is None or not request.path_info.startswith("/api/hcp/v1/"):
                detail = ("the access token is not valid" if found is None
                          else "an HCP access token opens /api/hcp/v1/ only")
                resp = problem_response(
                    401, type="https://hcp.me/problems/invalid-token", title="invalid token",
                    detail=detail, instance=request.path_info, hcp_version="1.0")
                resp["WWW-Authenticate"] = 'Bearer error="invalid_token"'
                return resp
            request.hcp_access = found.token
            request.auth_method = found.auth_method
            request.auth_credential = found.credential
            request._dont_enforce_csrf_checks = True
            return None

        # A product's own key (apps/products/models.ProductKey): the product speaking for
        # itself. It is no canopy user, so `request.user` stays anonymous, and it opens
        # /api/product/v1/ and nothing else — refused here, before any view, everywhere else.
        from apps.products.models import ProductKey  # noqa: PLC0415 — the bearer route's per-kind imports stay inside it, like the file's others

        if raw.startswith(ProductKey.PREFIX):
            from apps.api.errors import problem_response  # noqa: PLC0415 — only a product key's request pays for it, like the file's other route-specific imports

            if found is None:
                return problem_response(401, detail="the product key is not valid (revoked, or never minted)")
            if not request.path_info.startswith("/api/product/v1/"):
                return problem_response(403, detail="a product key opens /api/product/v1/ only")
            request.product_key = found.token
            request.auth_method = found.auth_method
            request.auth_credential = found.credential
            request._dont_enforce_csrf_checks = True
            return None

        if found is None:
            return None

        if found.kind == P.PAT:
            request.user = found.user
            # How this request authenticated — the assurance a turn's initiator
            # records (apps/harness/initiator.py). Absent means canopy's own
            # session did it. And WHICH token — not just "a PAT": without it a
            # script on someone's PAT and the web UI recorded identical turns.
            request.auth_method = found.auth_method
            request.auth_credential = found.credential
            request._dont_enforce_csrf_checks = True
            uncapped = _apply_acting_cap(request)
            if uncapped is not None:
                return uncapped
            # A turn's own login works for the person who started that turn: canopy-web
            # works them out here, on every request, so no agent has to remember to say
            # so (apps/harness/turn_asker.py). `X-Canopy-On-Behalf-Of` only asserts it:
            # naming anyone else is refused.
            from apps.harness import turn_asker  # noqa: PLC0415 — a PAT-route import, like the file's other route-specific imports

            if request.META.get("HTTP_X_CANOPY_ON_BEHALF_OF"):
                from apps.api.errors import problem_response  # noqa: PLC0415 — only a request sending X-Canopy-On-Behalf-Of pays for it, like the file's other route-specific imports

                try:
                    turn_asker.declare(request.user, found.credential,
                                       request.META["HTTP_X_CANOPY_ON_BEHALF_OF"])
                except turn_asker.Refused as exc:
                    return problem_response(403, detail=f"X-Canopy-On-Behalf-Of refused: {exc}")
            else:
                turn_asker.attach(request.user, found.credential)
            turn_asker.remember(request.user, found.credential)
            return

        # A CONTACT token must never be mistaken for a user. It resolves to no
        # `request.user` at all, so `LoginRequiredMiddleware` refuses every path
        # except the ones explicitly opened to contacts — the surface fails
        # closed by default rather than by each view remembering to check.
        if found.kind == P.CONTACT:
            ctok = found.token
            request.contact = ctok.contact
            request.contact_token = ctok
            request.delegated_app = ctok.app
            # The site's runner requirements (`sensitive_data`), from the token — never from
            # anything the request itself carries.
            request.runner_requirements = tuple(ctok.runner_requirements or ())
            # The one agent the site bound this arrival to, if it did.
            request.bound_agent_id = ctok.bound_agent_id
            # The host grant redeemed on this token's arrival: its page's grant.
            request.host_grant_id = ctok.host_grant_id
            # The relay channel the site signed for this arrival, "" for a widget.
            request.relay_channel = ctok.channel or ""
            request.auth_method = found.auth_method
            request.auth_credential = found.credential
            request._dont_enforce_csrf_checks = True
            return

        dtok = found.token

        # `site ∩ user` (apps/embedding/delegation.py): a site's token is not the
        # user's whole canopy. Refused HERE, before any view, and loudly — a
        # 401 would read as an expired token and send a host re-minting one
        # that is equally refused. Only when the token IS the identity: with a
        # canopy session already present the person at the browser is acting.
        from apps.embedding import delegation

        if not already_signed_in:
            # A token minted for ONE app framed on the site reaches that app's own routes only, and
            # not even the site's chat; every other delegated token, the chat surface only.
            scope = dtok.app_scope
            refused = (delegation.app_refusal(request.path_info, scope)
                       if scope and not delegation.reaches_app(request.method, request.path_info, scope, request.GET)
                       else delegation.refusal(request.path_info)
                       if not scope and not delegation.reaches(request.method, request.path_info) else None)
            if refused is not None:
                from apps.api.errors import problem_response

                return problem_response(403, detail=refused)

        # WHICH app is acting, for the surfaces whose answer depends on it
        # (`/api/embed/agents`). Kept here rather than re-resolved per view so
        # the app can only ever come from the token that authenticated the
        # request — never from a path, query or body the caller controls, which
        # is what stops one host reading another's agent allowlist. `None` on
        # every other auth path: there is no app behind a plain browser
        # request, and those surfaces must refuse rather than default.
        #
        # Stamped even when a SESSION already signed this request in, which is
        # not a detail: canopy embedding its own widget is same-origin, so the
        # browser attaches canopy's session cookie to the frame's XHRs. Returning
        # early here would mean the `Authorization` header is never read on exactly
        # that path — `delegated_app` would stay None and `/api/embed/agents`
        # would answer 403. Cross-origin hosts never hit it, because no cookie
        # rides along.
        request.delegated_app = dtok.app
        request.runner_requirements = tuple(dtok.runner_requirements or ())
        request.bound_agent_id = dtok.bound_agent_id
        request.own_panel = dtok.own_panel
        request.page_workspace = dtok.page_workspace
        request.page_app = dtok.page_app

        # Identity stays with the session when there is one. The token was
        # minted FOR that user by `/api/embed/token`, so they agree in practice;
        # where they somehow did not, the person at the browser is the safer
        # answer, and it is the one every other view on this request already saw.
        if not already_signed_in:
            request.user = found.user
            request.auth_method = found.auth_method
            request.auth_credential = found.credential

        # The host grant redeemed on this token's arrival — the grant of the page
        # the panel is on (`canopy_sessions.services.note_host_grant`).
        request.host_grant_id = dtok.host_grant_id
        # Safe with or without a session, and required with one: the frame
        # authenticates by header and holds no CSRF cookie for canopy, so its
        # writes (declaring page actions, posting a result) would 403 otherwise.
        # The exemption is granted only against a VALID delegated token, and a
        # cross-site attacker cannot set an `Authorization` header on a request
        # the browser will send without a preflight canopy would refuse.
        request._dont_enforce_csrf_checks = True


def _limit_caller_reach(user, cred: dict) -> None:
    """A caller token's MCP call reads as far as its turn reaches (`access.turn_reach`), as on
    REST. A credential naming no turn it can find reads no session at all: this only narrows."""
    from django.db.models import Q  # noqa: PLC0415 — only a caller-token call pays for it

    from apps.canopy_sessions import access as session_access  # noqa: PLC0415 — only a caller-token call pays for it
    from apps.harness.models import Turn  # noqa: PLC0415 — only a caller-token call pays for it

    turn = (Turn.objects.select_related("agent", "chat_session__agent")
            .filter(pk=cred.get("turn_id")).first() if cred.get("turn_id") else None)
    session_access.limit_reach(user, session_access.turn_reach(turn) if turn is not None else Q(pk__in=[]))


def _authenticate_mcp_call(request: HttpRequest) -> bool | HttpResponse | None:
    """An MCP tool call dispatched in-process (`apps/mcp/api_tools.py`).

    The MCP server already authenticated the caller; it hands the result over
    in the ASGI scope, which only that in-process transport builds — no network
    request can put a key there. The request then runs exactly as the caller's
    own token would against REST: their user, their `auth_method`, no CSRF (it
    is stateless), and it counts as a machine (`is_machine`), so the gates that
    refuse tokens refuse it too.

    None when the request is not one; True when it is; a refusal (an HttpResponse)
    when an act-as-you token's call reaches a route REST would refuse it — the same
    check as `_authenticate_act_as_token`, asked again of the route actually reached.
    """
    scope = getattr(request, "scope", None)
    principal = scope.get("canopy.mcp_principal") if isinstance(scope, dict) else None
    if not principal:
        return None
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.filter(pk=principal.get("user_id"), is_active=True).first()
    if user is not None:
        request.user = user
        request.auth_method = principal.get("auth_method") or "pat"
    cred = principal.get("credential")
    if cred:
        request.auth_credential = dict(cred)
    request.via_mcp = True
    request.mcp_tool = principal.get("mcp_tool") or ""
    if user is not None and cred and kinds.kind_of(cred) is kinds.KINDS[kinds.PAT]:
        # An agent's turn login through MCP is the same login as over REST: note it, so
        # a read that depends on whom the turn answers to (access leg 5) asks the same.
        from apps.harness import turn_asker  # noqa: PLC0415 — only an MCP call pays for it

        turn_asker.remember(user, cred)
    request._dont_enforce_csrf_checks = True
    if kinds.kind_of(cred) is kinds.KINDS[kinds.ACT_AS]:
        refused = _act_as_mcp_refusal(request, cred)
        if refused is not None:
            return refused
    # The same acting cap as the caller's REST call: the client's own
    # `X-Canopy-Acts-As` / `X-Canopy-Turn-Id` (forwarded by the MCP server), and a
    # caller token's own turn — so a capped turn cannot shed its cap through MCP.
    uncapped = _apply_acting_cap(request, turn_id=(cred or {}).get("turn_id"))
    if uncapped is not None:
        return uncapped
    if user is not None and cred and kinds.kind_of(cred) is kinds.KINDS[kinds.CALLER_TOKEN]:
        _limit_caller_reach(user, cred)
    return True


def _act_as_mcp_refusal(request: HttpRequest, cred: dict) -> HttpResponse | None:
    """An act-as-you token's MCP call, at the route it actually reached: the permission
    is re-read (stopped, expired, its turn ended) and the route re-checked
    (`act_as.route_refusal`), so MCP can reach nothing REST would refuse."""
    from apps.api.errors import problem_response  # noqa: PLC0415 — only an act-as request pays for it
    from apps.harness import act_as  # noqa: PLC0415 — only an act-as request pays for it

    grant, why = act_as.live_by_id(cred.get("act_as_grant"))
    if grant is None:
        return problem_response(401, detail=f"this act-as-you permission no longer signs in: {why}")
    routes = caller_token_routes
    is_tool = routes is not None and routes(request.method, request.path_info)
    body = _bound_body(request, grant)
    refused = act_as.route_refusal(request.method, request.path_info, grant.scope, is_tool=is_tool,
                                   bound=grant.bound_actions, body=body, query=request.GET)
    if refused is not None:
        return problem_response(403, detail=refused)
    act_as.pin_bound(request, grant.bound_actions, body)
    request.act_as_grant = grant
    return None


def _slash_hint(request: HttpRequest, is_tool: bool, allows=lambda path: True) -> str:
    """" Did you mean …?" when the refused path is a tool route but for its last slash, else "". Only words: the
    request stays refused, and an address `allows` turns down is not offered."""
    path = request.path_info
    other = path[:-1] if path.endswith("/") else f"{path}/"
    routes = caller_token_routes
    if is_tool or routes is None or not routes(request.method, other) or not allows(other):
        return ""
    return f". Did you mean {request.method} {other}? The slash at the end is part of the address"


def _bound_body(request: HttpRequest, grant) -> bytes | None:
    """A BOUND act-as permission's request body, for `act_as.route_refusal` to check against
    what it is bound to; None (refused, fail closed) when it cannot be read — over Django's
    `DATA_UPLOAD_MAX_MEMORY_SIZE`, say. Never read for a general grant. Django keeps what it
    read (`request._body`), so the view parses the same bytes."""
    if not grant.bound_actions:
        return None
    try:
        return request.body
    except Exception:  # noqa: BLE001 — unreadable is refused, never waved through
        logger.warning("act-as: could not read a bound request's body for %s", grant.pk)
        return None


def _authenticate_act_as_token(request: HttpRequest, raw: str) -> HttpResponse | None:
    """An act-as-you token (`apps/harness/act_as.py`) on REST: signs in as the PERSON who
    approved it, re-checked on every request — not stopped, inside its 30 minutes, and
    its turn still executing — and only on a route MCP serves as a tool that
    `act_as.route_refusal` allows for its scope. It never steps up (it is a machine
    caller), never mints (`kinds`), and never speaks for the person where only they may
    (`kinds.speaks_for_a_turn`)."""
    from apps.api.errors import problem_response  # noqa: PLC0415 — only an act-as request pays for it
    from apps.harness import act_as  # noqa: PLC0415 — only an act-as request pays for it

    grant, why = act_as.resolve(raw)
    if grant is None:
        return problem_response(401, detail=f"this act-as-you token does not sign in: {why}")
    routes = caller_token_routes
    is_tool = routes is not None and routes(request.method, request.path_info)
    body = _bound_body(request, grant)

    def refusal(path: str, tool: bool) -> str | None:
        return act_as.route_refusal(request.method, path, grant.scope, is_tool=tool, bound=grant.bound_actions, body=body,
                                    query=request.GET)

    refused = refusal(request.path_info, is_tool)
    if refused is not None:
        return problem_response(
            403, detail=refused + _slash_hint(request, is_tool, lambda path: refusal(path, True) is None))
    act_as.pin_bound(request, grant.bound_actions, body)
    request.user = grant.person
    request.auth_method = kinds.ACT_AS
    request.auth_credential = act_as.credential(grant)
    request.act_as_grant = grant
    request._dont_enforce_csrf_checks = True
    uncapped = _apply_acting_cap(request, turn_id=grant.turn_id)
    if uncapped is not None:
        return uncapped
    act_as.touch(grant)
    return None


#: Writes the call-log row for a REST request an act-as token made. The MCP app
#: registers it (`apps.mcp.apps.McpConfig.ready`), since the log is its table.
act_as_call_log: Callable[[HttpRequest, object, int], None] | None = None


#: Whether `METHOD path` is a route a caller token may reach over REST. The MCP app
#: registers it at startup (`apps.mcp.apps.McpConfig.ready` → `api_tools.is_tool_route`)
#: so this layer never imports the one above it; unset, no route qualifies and the
#: route fails closed.
caller_token_routes: Callable[[str, str], bool] | None = None

#: A confined email turn's own thread on canopy's mail routes. The mail app registers it
#: (`apps.mail.apps.MailConfig.ready` → `apps/mail/caller_thread.decide`): None when the
#: request is not a confined token's mail request, else `(login, None)` to run it as the
#: agent's own login held to that one thread, or `(None, reason)` to refuse it. Unset,
#: no confined token reaches mail.
caller_token_own_thread: Callable[[object, HttpRequest], tuple | None] | None = None


def _authenticate_caller_token(request: HttpRequest, raw: str) -> HttpResponse | None:
    """A conversation's caller token (`apps/harness/caller_tokens.py`) on REST.

    A project turn's session acts as the person who asked, and
    its canopy CLI needs REST for that, not only MCP. Accepted only as the MCP
    route accepts it, so nothing new is granted:

    * the SCOPED (full-profile) kind only, naming a canopy user, not sensitive —
      a confined token is held to its profile's tools, which REST has no way
      to apply, so it is refused here;
    * re-resolved on every request, so it follows the conversation's current
      asker and voids exactly when `resolve` says it does;
    * only on a route the MCP server serves as a tool (`caller_token_routes`)
      — what MCP leaves out (minting a PAT, the person's own memory switches and
      grants, the runner protocol) is refused, never quietly reachable over REST.
      The one addition is reading the secrets shared with the token's OWN chat
      (`caller_tokens.reads_its_chat_secrets`), which the chat key beside it decides;
    * for an AGENT's turn (`grant.read_only`), only to READ (GET) and drive the asker's
      own open page: the asker granted no act-as-you permission, so a write is refused,
      as MCP refuses it. A repo chat's token is the person's own tool and keeps writes;
    * with the caller's acting cap, as `_authenticate_mcp_call` applies it.

    One CONFINED exception: an email turn reads and replies on the one thread that started
    it, as its agent's own login and held to that thread (`caller_token_own_thread`)."""
    from apps.api.errors import problem_response  # noqa: PLC0415 — only a caller-token request pays for it, like the file's other route-specific imports
    from apps.harness import caller_tokens  # noqa: PLC0415 — only a caller-token request pays for it, like the file's other route-specific imports

    grant = caller_tokens.resolve(raw)
    own_thread = caller_token_own_thread
    decided = own_thread(grant, request) if grant is not None and own_thread is not None else None
    if decided is not None:
        login, refusal = decided
        if refusal:
            return problem_response(403, detail=refusal)
        return _sign_in_own_thread(request, grant, login)
    if grant is None or not grant.all_tools or grant.sensitive or grant.user is None:
        return problem_response(401, detail=(
            f"this caller token does not reach REST: {caller_tokens.rest_refusal(raw)}"))
    routes = caller_token_routes
    if not caller_tokens.reads_its_chat_secrets(grant, request) and (
            routes is None or not routes(request.method, request.path_info)):
        return problem_response(403, detail=(
            "a caller token reaches only the routes canopy's MCP server serves as tools, "
            "and this is not one") + _slash_hint(request, False))
    if grant.read_only and request.method not in ("GET", "HEAD", "OPTIONS") \
            and not caller_tokens.drives_the_page(request.method, request.path_info):
        # Read-only, as on MCP (`mcp.turn_scope.READ_ONLY_REFUSAL`): the asker granted
        # the agent no act-as-you permission, so it may read as them and never write.
        return problem_response(403, detail=(
            "this session reaches canopy as the person who asked only to read: the agent "
            "can't act as them here, because they haven't granted it an act-as-you "
            "permission. Do it as the agent's own login — the `canopy` CLI acts as the "
            "agent — or ask them to do it."))
    turn_id = str(grant.turn.pk)
    request.user = grant.user
    request.auth_method = kinds.CALLER_TOKEN
    request.auth_credential = {"type": kinds.CALLER_TOKEN, "id": grant.token_id,
                               "label": f"turn:{turn_id}", "turn_id": turn_id}
    request._dont_enforce_csrf_checks = True
    uncapped = _apply_acting_cap(request, turn_id=turn_id)
    if uncapped is not None:
        return uncapped
    # How far this token reads, as the asker (the same call on MCP, below).
    from apps.canopy_sessions import access as session_access  # noqa: PLC0415 — only a caller-token request pays for it, like the file's other route-specific imports

    session_access.limit_reach(request.user, session_access.turn_reach(grant.turn))
    return None


def _sign_in_own_thread(request: HttpRequest, grant, login) -> None:
    """A confined email turn's request on its own thread (`apps/mail/caller_thread.py`): it runs
    as the agent's own login, the identity its mailbox answers as; the mail views hold it to
    that thread. No acting cap or session reach: it reads nothing but the thread."""
    turn_id = str(grant.turn.pk)
    request.user = login
    request.auth_method = kinds.CALLER_TOKEN
    request.auth_credential = {"type": kinds.CALLER_TOKEN, "id": grant.token_id,
                               "label": f"turn:{turn_id}", "turn_id": turn_id, "own_thread": True}
    request._dont_enforce_csrf_checks = True
    return None


#: The credentials that may mint another credential (a PAT, a session) — `may_mint`
#: in `apps/tokens/kinds.py` — besides a browser session, which records none.
#: Everything else is deliberately narrower than a PAT — an OAuth access token lives an hour and
#: dies with its grant ("Disconnect"), a delegated token is a site's, bounded to
#: `site ∩ user`, a caller token lives as long as its conversation's asker — so
#: trading one for a never-expiring PAT or a week-long cookie would launder away
#: exactly the limit that made it safe to hand out. An allowlist, so a kind
#: added later is refused until someone decides otherwise.
MINTING_CREDENTIALS = kinds.names(may_mint=True) - {kinds.SESSION}


def minting_refusal(request: HttpRequest, *, locked: bool = False) -> str | None:
    """Why this request may not mint a credential, or None when it may.

    Reads the credential the middleware recorded (`auth_credential`), never a
    header, so it agrees with whatever actually authenticated the request. A
    person's browser session records none and may mint; so may a plain PAT, which is
    already the most a token can be. A login issued for one turn or one machine ends
    with it, and a session minted from a token ends with that token, so neither may
    mint something that outlives it.

    `locked`: what this route mints is never handed to the caller. It is sealed to a
    machine proved by its device key, or waits for a person's passkey, so a turn's or
    machine's login may ask for it."""
    cred = getattr(request, "auth_credential", None)
    if not cred:
        if not locked and is_minted(getattr(request, "session", None)):
            return ("A credential cannot be minted from a session that a token opened: it would outlive "
                    "that token. Sign in to canopy in a browser.")
        return None
    kind = cred.get("type") or "unknown"
    if kind not in MINTING_CREDENTIALS:
        return (
            f"A credential cannot be minted with a {kind} token: it would outlive the "
            "limits that token carries. Sign in to canopy in a browser, or use a "
            "personal access token."
        )
    if not locked and issued_for_a_turn_or_machine(request):
        return ("A credential cannot be minted with a login issued for one turn or one machine: it would "
                "outlive that login. A person can mint it, signed in to canopy in a browser.")
    return None


def issued_for_a_turn_or_machine(request: HttpRequest) -> bool:
    """The request came with an agent login canopy-web issued for one turn, session or machine."""
    from apps.harness.models import MachineAgentToken, TurnAgentToken  # noqa: PLC0415 — only a mint asks

    kind = kinds.of_request(request)
    token_id = (getattr(request, "auth_credential", None) or {}).get("id")
    return kind is not None and kind.name == kinds.PAT and token_id is not None and (
        TurnAgentToken.objects.filter(token_id=token_id).exists()
        or MachineAgentToken.objects.filter(token_id=token_id).exists())


def _apply_acting_cap(request: HttpRequest, *, turn_id=None) -> HttpResponse | None:
    """Lower `request.user` to the role the client or its turn acts as
    (`apps/workspaces/role_cap.py`). `turn_id`: the turn the credential itself was issued for.

    When that cannot be worked out, a request that says it acts lower, or that names a turn
    (which may), is refused with a 503 to try again: it must not run at the person's full
    role. A request that does neither carries no cap and goes on."""
    from apps.workspaces import role_cap  # noqa: PLC0415 — the bearer route's imports stay inside it, like the file's others

    try:
        role_cap.apply_to_request(request)
        if turn_id:
            role_cap.apply(request.user, role_cap.turn_cap(turn_id, request.user))
    except Exception:  # noqa: BLE001 — answered below, as a refusal or as no cap
        logger.exception("acting cap lookup failed")
        if turn_id or role_cap.may_be_capped(request):
            from apps.api.errors import problem_response  # noqa: PLC0415 — only a refusal pays for it, like the file's others

            refused = problem_response(503, title="Acting role unavailable", detail=(
                "canopy could not work out the role this request acts as, so it was not run. Try again."))
            refused["Retry-After"] = "2"
            return refused
    return None
