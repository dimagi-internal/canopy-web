"""The two browser legs of connecting an external account (person or agent).

Both are per workspace: `/auth/connections/<provider>/<workspace>/start|callback/`.
The flow runs with that workspace's app (its client), the callback URL is the one
that workspace's admin registers with the provider, and a callback completes only
a flow begun for the same provider AND workspace (`bad_state` otherwise, nothing
exchanged): a code is only ever exchanged by the client it was issued to.

A person connects in a workspace they can read (another one is a 404). An agent
connects with its own workspace's app, so its start names that workspace (any
other is a 404).

Bare Django views, for the reason `apps.github_connect.views` gives: redirects
and the session do not fit the Ninja contract. Login is required on both; they
are not in `PUBLIC_PATH_PREFIXES`.

`agent=<slug>` makes the connection the agent's rather than the caller's, and
needs the caller to be an admin of it. That is checked at START and again at
CALLBACK, because the callback may arrive minutes later and admin can be
revoked in between; a revoked admin must not be able to finish attaching a
login to the agent. An agent's start is a POST only (CSRF-checked): a GET link
could otherwise be used to make an admin's browser attach whatever provider
login it holds to the agent. The provider is also asked to show a login where
it supports one (`Provider.authorize_params(owner_kind="agent", owner=agent)`;
Salesforce: `prompt=login consent`), so the account is chosen, not inherited.

A person's flow is checked at callback too: the user who started it must be the
one finishing it (the session is the same browser, but it may have changed
hands between the legs).

Connecting needs the owner's vault key (the person's, or the admin connecting an
agent's), because the token is sealed to it: without one the start lands refused
(`no_vault_key`, with `setup=` naming where to set one up) and nothing is parked.

A person's start may name limits, which the owner then sees on the connection's page:
`lend_minutes` (`LEND_MINUTES`; anything else lands `bad_lend`, never a connection
with no limit) and `owner_turns_only=1` (`Connection`). `for_agent=<slug>` only offers
that agent on the connection's page, to share with by a passkey; it grants nothing.

A person's start may instead name `temporary=1` with `for_agent=<slug>`
(`apps.connections.temporary`): an access token alone, for that agent, for turns that person
starts. No vault key is needed, there is no sharing, and it lands back on `return_to` with
`?connection=<provider>&status=ok`. Reasons of its own: `temporary_unsupported`, for a provider
that cannot be asked for no refresh token, and `bad_agent`, for a slug not in this workspace.
`temporary=1&for_screens=1` (and no `for_agent`) keeps it instead for the person's own calls
from screens (`temporary.for_screens`): how a Drive page gets its access (an agent's own login is sent to the
page that names the agent's connection instead, `agent_logins`). With
`for_app=<workspace>/<key>` it is for that workspace app's pages alone (the app asks for itself;
`bad_app` unless the person may open that app, an enabled app in this workspace); without, for the
person's screens in this workspace that are in no app.
For a provider whose grants renew (`temporary.renews`: Salesforce), a GET of that start lands on the
page where the person chooses how long (`/w/<workspace>/connections/<provider>/allow`), whose form
POSTs it back with `minutes` (`temporary.grant_length`; anything else lands `bad_duration`). Such a
grant is for screens only: with `for_agent` it is `temporary_unsupported`.

A connect that succeeds lands on the success screen,
`/w/<workspace>/connections/<id>/connected?return_to=<return_to>&just_connected=1`, which says plainly
what was connected and who can use it now, and links on to the connection's page for the
rest. One that names limits or `for_agent` exists to be shared, so it lands straight on
the connection's page, `/w/<workspace>/connections/<id>?return_to=<return_to>` (plus
`&agent=<for_agent>` when named), where the owner's browser opens the sealed token and
shares it. Any other outcome lands back on a
same-site `return_to` with `?connection=<provider>&status=error&reason=<code>`;
reasons: `not_configured` (also when the workspace has no app for this owner's audience: a Google
connection of a person's uses the workspace's people client, an agent's its agents client, and one never
stands in for the other), `no_vault_key`, `bad_lend`, `bad_state`, `bad_app`, `forbidden` (the caller
no longer administers the agent, the agent left the workspace, or the person
left it), `access_denied`,
`insufficient_scope`, `wrong_account` (the provider signed in an account this
owner may not connect: not the agent's own, or outside the app's allowed
domains), `owner_changed` (the account is connected with another vault key, and a
connection's key never changes: disconnect it first), `provider_error`.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from django.contrib.auth.decorators import login_required
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
)
from django.urls import reverse
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods
from ninja.errors import HttpError

from apps.agents.models import Agent

from . import agent_logins, declarations, providers, screen_scopes, services, temporary

DEFAULT_RETURN = "/settings"
#: A lend for a while, in minutes: long enough to be used, and no longer than the week an
#: unverified Google app's refresh tokens last anyway.
LEND_MINUTES = range(5, 7 * 24 * 60 + 1)
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _safe_return_to(value: str | None) -> str:
    """A same-site path, else `/settings`. Rejects absolute URLs, `//host`, and
    backslash tricks that browsers normalize into `//host`."""
    v = value or ""
    if (
        not v.startswith("/")
        or v.startswith("//")
        or "\\" in v
        or any(c in v for c in "\r\n\t")
        # No host is allowed, so only a relative URL passes (CodeQL models this sanitizer).
        or not url_has_allowed_host_and_scheme(v, allowed_hosts=set(), require_https=True)
    ):
        return DEFAULT_RETURN
    return v


def _land(request: HttpRequest, return_to: str, provider: str, status: str, reason: str = "", **extra: str):
    """Redirect to `return_to` (under SCRIPT_NAME, as `github_connect` does) with
    the outcome appended, keeping any query it already had."""
    parts = urlsplit(_safe_return_to(return_to))
    params = parse_qsl(parts.query, keep_blank_values=True)
    params += [("connection", provider), ("status", status)]
    if reason:
        params.append(("reason", reason))
    params += list(extra.items())
    url = f"{request.META.get('SCRIPT_NAME', '')}{parts.path}?{urlencode(params)}"
    if parts.fragment:
        url += f"#{parts.fragment}"
    # Already same-site by construction; re-checked on the final URL, where CodeQL
    # can see the guard (it loses _safe_return_to through urlsplit).
    if not url_has_allowed_host_and_scheme(url, allowed_hosts=set(), require_https=True):
        url = DEFAULT_RETURN
    return HttpResponseRedirect(url)


def _redirect_uri(request: HttpRequest, provider: str, workspace: str) -> str:
    # reverse(), not request.path: see github_connect.views._redirect_uri.
    return request.build_absolute_uri(reverse("connections_callback", args=[provider, workspace]))


def _check_provider(provider: str) -> None:
    try:
        providers.get_class(provider)
    except providers.UnknownProvider:
        raise Http404("unknown provider") from None


@login_required
@require_http_methods(["GET", "POST"])
def connections_start(request: HttpRequest, provider: str, workspace: str) -> HttpResponse:
    _check_provider(provider)
    if request.method != "POST" and "agent" in request.GET:
        return HttpResponseNotAllowed(["POST"])
    params = request.POST if request.method == "POST" else request.GET
    return_to = _safe_return_to(params.get("return_to"))
    slug = params.get("agent")
    if slug:
        agent = Agent.objects.filter(slug=slug).first()
        # An agent connects with its own workspace's app: any other workspace is
        # "no such agent here", whether or not the caller administers it.
        if agent is None or agent.workspace_id != workspace:
            raise Http404("unknown agent")
        if not agent.is_admin(request.user):
            return HttpResponseForbidden("admin of that agent required")
        owner, owner_obj = ("agent", agent.pk), agent
    else:
        # 404, not 403: whether a workspace exists is not told to a non-member.
        if not services.person_may_use(request.user, workspace):
            raise Http404("unknown workspace")
        owner, owner_obj = ("user", request.user.pk), request.user
    lend_minutes = None
    if not slug and params.get("lend_minutes"):
        try:
            lend_minutes = int(params["lend_minutes"])
        except ValueError:
            lend_minutes = -1
        if lend_minutes not in LEND_MINUTES:
            return _land(request, return_to, provider, "error", "bad_lend")
    for_agent = params.get("for_agent", "")
    short_lived = not slug and params.get("temporary") == "1"
    # A person's own screens may sign in with a parent's app the parent shares (`app_serving`); every
    # other connect uses this workspace's own app.
    screens = short_lived and params.get("for_screens") == "1" and not for_agent
    # What a grant for screens is for: one app (it asks for itself), or the screens in no app.
    for_app = params.get("for_app", "") if screens else ""
    app_page = _app_surface(request, workspace, for_app) if for_app else None
    if for_app and app_page is None:
        return _land(request, return_to, provider, "error", "bad_app")
    # An agent's own login gets no grant of its own: its screens use the agent's connection. The page says so.
    if screens and (own := agent_logins.agent_for(request.user, provider, workspace)) is not None:
        return _allow_page(request, workspace, provider, return_to, for_app, own_agent=own.slug)
    # Whose connection it is decides which of the workspace's apps it uses (`services.audience_for`: Google's
    # people or agents client), never a choice made here; the other audience's app never stands in.
    audience = services.audience_for(provider, owner[0])
    try:
        app = (services.app_serving if screens else services.app_for)(workspace, provider, audience=audience)
    except services.NotConfigured:
        if short_lived or not providers.get_class(provider).register_url:
            return _land(request, return_to, provider, "error", "not_configured")
        app = None  # canopy registers this workspace's client itself, below, once the connect can go ahead
    if short_lived:
        # A grant that renews holds a refresh token, which is never handed to a turn: screens only.
        if not temporary.supported(provider) or (temporary.renews(provider) and not screens):
            return _land(request, return_to, provider, "error", "temporary_unsupported")
        # For the person's own screens (no agent), or lent to one agent.
        if not screens and temporary.agent_for(workspace, for_agent) is None:
            return _land(request, return_to, provider, "error", "bad_agent")
        grant_minutes = None
        if temporary.renews(provider):
            # A grant that can last days is chosen on canopy's own page (`ALLOW_PAGE`), and only that
            # page's form (a POST, CSRF-checked) starts one: a link alone never allows a long grant.
            if request.method != "POST":
                return _allow_page(request, workspace, provider, return_to, for_app)
            if temporary.grant_length(provider, params.get("minutes")) is None:
                return _land(request, return_to, provider, "error", "bad_duration")
            grant_minutes = int(params["minutes"]) if params.get("minutes") else None
        # An app's pages ask only for what their own calls need of the scopes this workspace's app has.
        scopes = (screen_scopes.needed(app_page, provider, tuple(app.extra_scopes)) if app_page is not None else None)
        # The callback is the app's own workspace's: the one registered at the provider.
        return HttpResponseRedirect(services.begin(
            request.session, app=app, owner=owner, redirect_uri=_redirect_uri(request, provider, app.workspace_id),
            return_to=return_to, for_agent=for_agent, temporary=True, for_screens=screens,
            surface_workspace=workspace, grant_minutes=grant_minutes, for_app=for_app,
            scopes=scopes))
    try:
        services.owner_keyset(owner[0], owner_obj, request.user)
    except services.ConnectionError as e:  # no vault key: nothing to seal to, so nothing is begun
        return _land(request, return_to, provider, "error", e.code, setup=services.VAULT_KEY_SETUP)
    redirect_uri = _redirect_uri(request, provider, workspace)
    if app is None:
        try:
            app = services.app_or_register(workspace, provider, redirect_uri, by=request.user)
        except services.NotConfigured:
            return _land(request, return_to, provider, "error", "not_configured")
        except providers.ProviderError as e:
            services.log_registration_failed(provider, by=request.user, error=e)
            return _land(request, return_to, provider, "error", "provider_error")
    url = services.begin(request.session, app=app, owner=owner,
                         redirect_uri=redirect_uri, return_to=return_to,
                         lend_minutes=lend_minutes, owner_turns_only=not slug and params.get("owner_turns_only") == "1",
                         for_agent=for_agent if not slug and _SLUG.fullmatch(for_agent) else "")
    return HttpResponseRedirect(url)


def _finishing(request: HttpRequest, provider: str) -> HttpResponse:
    """A page that shows at once and reloads this same callback with `go=1`, which does the work.

    Finishing calls the provider (twice, up to 15 seconds each) before it can redirect; until then the browser
    would sit on the provider's own page as if nothing had happened. Nothing is checked or spent here: the reload
    does all of it. A meta refresh of 0 replaces this page in the tab's history."""
    title = escape(providers.get_class(provider).title)
    url = escape(f"{request.path}?{request.GET.urlencode()}&go=1")
    response = HttpResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="0;url={url}">
<title>Connecting {title}</title>
<style>
:root {{ color-scheme: light dark }}
body {{ margin: 0; min-height: 100vh; display: grid; place-content: center; justify-items: center; gap: 12px;
  font: 15px/1.5 system-ui, sans-serif; background: Canvas; color: CanvasText }}
p {{ margin: 0 }}
.wheel {{ width: 24px; height: 24px; border-radius: 50%; border: 3px solid GrayText; border-top-color: transparent;
  animation: turn 1s linear infinite }}
@keyframes turn {{ to {{ transform: rotate(360deg) }} }}
@media (prefers-reduced-motion: reduce) {{ .wheel {{ animation-duration: 4s }} }}
</style></head>
<body><div class="wheel" aria-hidden="true"></div>
<p role="status">Connecting {title}…</p></body></html>""")
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"  # the address carries the sign-in code
    return response


@login_required
@require_http_methods(["GET"])
def connections_callback(request: HttpRequest, provider: str, workspace: str) -> HttpResponse:
    _check_provider(provider)
    # A browser's own page load gets something to look at first; anything else goes straight on.
    if request.headers.get("Sec-Fetch-Mode") == "navigate" and request.GET.get("code") and "go" not in request.GET:
        return _finishing(request, provider)
    state = request.GET.get("state") or ""
    parked = services.pending_for(request.session, state) if state else None
    return_to = (parked or {}).get("return_to") or DEFAULT_RETURN

    # A callback for another provider or workspace than the flow began with
    # (an OAuth mix-up): refused before anything else, nothing exchanged.
    if parked is None or parked.get("provider") != provider or parked.get("workspace") != workspace:
        return _land(request, return_to, provider, "error", "bad_state")

    # Re-authorize what `start` checked, since either may have changed between
    # the legs: the caller still administers the agent and the agent is still in
    # this workspace (it connects with its own workspace's app only); a person's
    # flow finishes only for the person who started it, still a member here.
    if parked.get("owner_kind") == "agent":
        agent = Agent.objects.filter(pk=parked.get("owner_id")).first()
        allowed = agent is None or (agent.is_admin(request.user) and agent.workspace_id == workspace)
    else:
        # Where the screens are (a sub-workspace using this app), else the app's own workspace.
        allowed = (parked.get("owner_id") == request.user.pk
                   and services.person_may_use(request.user, parked.get("surface_workspace") or workspace))
        # A grant for one app: the person may still open that app (it may have been switched off meanwhile).
        if allowed and parked.get("for_app"):
            allowed = _app_surface(request, parked.get("surface_workspace") or workspace, parked["for_app"]) is not None
    if not allowed:
        services.spend(request.session, state)  # nothing exchanged, nothing stored
        return _land(request, return_to, provider, "error", "forbidden")

    if request.GET.get("error"):  # the user declined, or the provider refused
        reason = services.authorize_refused(request.session, provider=provider, state=state,
                                            error=request.GET["error"], by=request.user)
        return _land(request, return_to, provider, "error", reason)

    if parked.get("temporary"):
        try:
            temporary.complete(request.session, provider=provider, workspace=workspace,
                               code=request.GET.get("code") or "", state=state,
                               redirect_uri=_redirect_uri(request, provider, workspace), by=request.user)
        except services.ConnectionError as e:
            return _land(request, return_to, provider, "error", e.code)
        return _land(request, return_to, provider, "ok")

    try:
        conn = services.complete(request.session, provider=provider, workspace=workspace,
                                 code=request.GET.get("code") or "", state=state,
                                 redirect_uri=_redirect_uri(request, provider, workspace), by=request.user)
    except services.ConnectionError as e:  # the service logs a provider failure itself
        extra = {"setup": services.VAULT_KEY_SETUP} if e.code == "no_vault_key" else {}
        return _land(request, return_to, provider, "error", e.code, **extra)
    return _connected(request, workspace, conn, return_to, for_agent=parked.get("for_agent") or "")


def _app_surface(request: HttpRequest, workspace: str, for_app: str) -> declarations.Surface | None:
    """The pages of `for_app` (`"<workspace>/<key>"`), when it is an app of THIS workspace whose pages the person
    may open, else None: the same check every call from that app's pages makes (`declarations.resolve_surface`)."""
    ws, _, key = for_app.partition("/")
    if ws != workspace or not key:
        return None
    try:
        return declarations.resolve_surface(request, {"kind": "app", "workspace": ws, "key": key})
    except (HttpError, LookupError):
        return None


def _allow_page(request: HttpRequest, workspace: str, provider: str, return_to: str,
                for_app: str = "", *, own_agent: str = "") -> HttpResponse:
    """Redirect (under SCRIPT_NAME) to the page where the person chooses how long to allow `provider`,
    for the app that asked (`for_app`) or their screens in no app in `workspace`, carrying `return_to`.
    That page posts back here with `minutes` (and `for_app`). With `own_agent`, the slug of the agent
    whose own login this is, it says instead where that agent's connection is made (`agent_logins`)."""
    query = urlencode({"return_to": _safe_return_to(return_to), **({"for_app": for_app} if for_app else {}),
                       **({"own_agent": own_agent} if own_agent else {})})
    url = (f"{request.META.get('SCRIPT_NAME', '')}/w/{quote(workspace, safe='')}/connections/"
           f"{quote(provider, safe='')}/allow?{query}")
    if not url_has_allowed_host_and_scheme(url, allowed_hosts=set(), require_https=True):
        url = DEFAULT_RETURN
    return HttpResponseRedirect(url)


def _connected(request: HttpRequest, workspace: str, conn, return_to: str, *, for_agent: str = ""):
    """Redirect (under SCRIPT_NAME) to the connection's success screen, or its own page when the
    connect named limits or an agent, carrying `return_to` for where the browser goes after it and
    `agent` to offer to share with there."""
    screen = "" if for_agent or conn.limited else "/connected"
    # `just_connected=1` lets the success screen store an agent's connection in its vault once,
    # right on arrival; the page strips it, so a reload or a shared link never prompts.
    query = urlencode({
        "return_to": _safe_return_to(return_to),
        **({"agent": for_agent} if for_agent else {}),
        **({"just_connected": "1"} if screen else {}),
    })
    url = f"{request.META.get('SCRIPT_NAME', '')}/w/{quote(workspace, safe='')}/connections/{conn.pk}{screen}?{query}"
    if not url_has_allowed_host_and_scheme(url, allowed_hosts=set(), require_https=True):
        url = DEFAULT_RETURN
    return HttpResponseRedirect(url)
