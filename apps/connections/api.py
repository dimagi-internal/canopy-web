"""The JSON half of connections: a workspace's apps, status and disconnect.

Errors from the service layer become responses in one place, `problem_for`.

Four routers, because the URLs live under four prefixes (see `apps/api/api.py`):
`router` at `/connections` (a person's own), `agents_router` at `/agents`
(an agent's, admin-only), `me_router` at `/me/connections` (a person's CLI on
their own enrolled computer: material, lease, write-back) and
`workspaces_router` at `/workspaces` (a workspace's apps, its admins').
A runner's material and write-back are `api_turns.py` and `api_runner.py`.
The browser legs of connecting are bare views (`views.py`).
"""
from __future__ import annotations

import uuid
from typing import Any, Literal

from django.conf import settings
from django.db.models import Count, Prefetch, Q
from django.http import HttpRequest
from django.shortcuts import get_object_or_404
from django.urls import reverse
from ninja import Router, Status
from ninja.errors import HttpError

from apps.agents.gates import agent_for_admin, agent_for_read
from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.errors import ProblemError
from apps.api.route_gates import gate
from apps.common.request_context import CLIENT_HEADER
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys import stepup
from apps.tokens import kinds
from apps.workspaces import permissions as perms
from apps.workspaces import services as workspaces
from apps.workspaces import teams
from apps.workspaces.gates import workspace_for
from apps.workspaces.links import base_url

from . import (
    agent_logins,
    call_service,
    choices,
    declarations,
    mcp_catalog,
    proofs,
    providers,
    server_key,
    services,
    sharing,
    temporary,
    tokens,
)
from . import recipients as rcpt
from .models import (
    Connection,
    ConnectionApp,
    ConnectionGrant,
    ConnectionSurfaceShare,
    ConnectionTeamShare,
    TemporaryAccess,
)
from .problems import problem_for, problem_for_call, problem_for_wire
from .schemas import (
    AgentToolsOut,
    BrowserSigninOut,
    ConnectionAppIn,
    ConnectionAppOut,
    ConnectionAppsOut,
    ConnectionCallIn,
    ConnectionCallOut,
    ConnectionChoicesIn,
    ConnectionChoicesOut,
    ConnectionMaterialOut,
    ConnectionOperationIn,
    ConnectionOperationOut,
    ConnectionOut,
    ConnectionsOut,
    ConnectionStatementOut,
    DisconnectOut,
    LeaseIn,
    LeaseOut,
    MyMachineOut,
    NeedsUpdateOut,
    OptionFieldOut,
    OwnAgentOut,
    ProviderOut,
    ReconnectRequiredIn,
    ScopeChoiceOut,
    ServerUseIn,
    ShareIn,
    ShareStateOut,
    SurfaceShareIn,
    SurfaceShareOut,
    SurfaceSharePreviewOut,
    SurfaceSharesOut,
    TeamShareOut,
    TemporaryAccessOut,
    TemporaryEndedOut,
    ToolClassesIn,
    UnreachableOut,
    WaitingOut,
    WriteBackIn,
    WriteBackOut,
)
from .wire import WireError

router = Router(auth=session_auth, tags=["connections"])
agents_router = Router(auth=session_auth, tags=["connections"])
me_router = Router(auth=session_auth, tags=["connections"])
workspaces_router = Router(auth=session_auth, tags=["connections"])


def _person_provider_rows(user) -> list[ProviderOut]:
    # One row per (workspace I can read with the provider set up, provider); a
    # provider set up nowhere of mine still lists once, unconfigured.
    rows = []
    for c in providers.CLASSES.values():
        found = (services.self_registering_for_person(user, c.name) if c.register_url
                 else [a.workspace for a in services.apps_for_person(user, c.name)])
        title = services.audience_title(c.name, services.audience_for(c.name, "user"))
        rows += [ProviderOut(name=c.name, title=title, workspace=w.slug,
                             workspace_name=w.display_name, configured=True) for w in found]
        if not found:
            rows.append(ProviderOut(name=c.name, title=title, configured=False))
    return rows


def _agent_provider_rows(agent: Agent) -> list[ProviderOut]:
    # The agent's own workspace's apps, set up or not: the only ones it connects with. For a provider with an app
    # per audience, only its agents app (`services.audience_for`).
    apps = {a.provider: a
            for a in ConnectionApp.objects.filter(workspace_id=agent.workspace_id, removed_at__isnull=True)
            if a.audience == services.audience_for(a.provider, "agent")}
    name = agent.workspace.display_name
    return [ProviderOut(name=c.name, title=services.audience_title(c.name, services.audience_for(c.name, "agent")),
                        workspace=agent.workspace_id, workspace_name=name,
                        configured=bool(c.register_url)
                        or (c.name in apps and providers.for_app(apps[c.name]).is_configured()))
            for c in providers.CLASSES.values()]


def _reaches(conn: Connection) -> list[str]:
    cls = providers.CLASSES.get(conn.provider)
    return cls.reach_of(tuple(conn.scopes.split())) if cls else []


def _missing_scopes(conn: Connection) -> list[ScopeChoiceOut]:
    # What the app asks for now that this grant lacks: an admin chose a scope after
    # it was connected. Labelled from the provider's menu (else the scope itself).
    cls = providers.CLASSES.get(conn.provider)
    if cls is None:
        return []
    return [ScopeChoiceOut(scope=sc, label=cls.scope_choices.get(sc, sc))
            for sc in providers.for_app(conn.app).missing_scopes(tuple(conn.scopes.split()))]


def _statement(conn: Connection, *, lent: bool = False) -> ConnectionStatementOut:
    # The statement names agents by pk (what endorsements sign); shown by slug. Which
    # computers its owner uses it on is not the business of a grantee's admins (`lent`). An agent
    # taken off it is lent it no more, though the signed statement may still name it: left out.
    st = conn.statement or {}
    gone = sharing.removed_agent_pks(conn) if st.get("agents") else set()
    pks = [int(a) for a in st.get("agents", []) if str(a).isdecimal() and int(a) not in gone]
    slugs = dict(Agent.objects.filter(pk__in=pks).values_list("pk", "slug")) if pks else {}
    return ConnectionStatementOut(version=conn.statement_version, agents=sorted(slugs[p] for p in pks if p in slugs),
                                  my_computers=[] if lent else sorted(st.get("my_computers", [])),
                                  endorsers=sorted(st.get("endorsers", [])))


def _holders(conn: Connection, *, lent: bool = False) -> list[str]:
    # The runners whose device keys the refresh envelope is sealed to now. Which computers
    # its owner uses it on is not the business of a grantee's admins.
    hidden = set((conn.statement or {}).get("my_computers") or []) if lent else set()
    return sorted({k.runner.name for k in rcpt.holders(conn)
                   if not rcpt.names_of(k) & hidden
                   # A replaced fleet machine is named only by the key it shared with those that run now.
                   and not (k.runner.fleet_id and k.runner.status == Runner.RETIRED)})


def _fingerprint(jkt: str) -> str:
    # As the browser shows a key (`vault/zk.ts` `fingerprint`): eight groups of four.
    s = "".join(c for c in jkt if c.isalnum()).upper()[:32]
    return " ".join(s[i:i + 4] for i in range(0, len(s), 4))


def _my_machines(conn: Connection) -> list[MyMachineOut]:
    jkts = (conn.statement or {}).get("my_computers") or []
    if conn.user_id is None or not jkts:
        return []
    v3 = sharing.statement_v(conn) == 3
    return [MyMachineOut(jkt=t, name=k.runner.name, fingerprint=_fingerprint(t))
            for k in rcpt.my_machines(conn.user, jkts, v3=v3) for t in [rcpt.v3_key(k)[0] if v3 else k.ecdh_jkt]]


def _lent_by(conn: Connection) -> str:
    # What an agent's list calls whoever lent it this: the agent's slug, or the person's name.
    if conn.agent_id is not None:
        return conn.agent.slug
    return conn.user.get_full_name() or conn.user.email or conn.user.get_username()


def _switch_shown(conn: Connection) -> bool:
    # Only when canopy-web can actually be used for it: with no key, Turn on would lead to a Share
    # screen with no box. A row already on keeps its switch, so that it can be turned off. A lend
    # with limits has none: it is never canopy-web's.
    calls = getattr(providers.CLASSES.get(conn.provider), "server_calls", False)
    return bool(calls and not conn.limited and (server_key.available() or conn.server_use))


#: A connection's grants with their agents and the agents' workspaces, in one query.
_GRANTS = Prefetch("grants", queryset=ConnectionGrant.objects.select_related("agent__workspace"))


def _out(conn: Connection, *, usable: bool, viewer, granted_from: str | None = None, facts=None,
         replaced=None, unfinished: bool = False) -> ConnectionOut:
    out = _out_raw(conn, usable=usable, granted_from=granted_from, facts=facts, replaced=replaced)
    if unfinished:
        out = out.model_copy(update={"unfinished": True})
    return _concealed(out, conn, viewer)


def _concealed(out: ConnectionOut, conn: Connection, viewer) -> ConnectionOut:
    """`out` as `viewer` may read it: an agent it is lent to inside a team `viewer` is not in is
    "an agent elsewhere", never its slug (docs/architecture/teams.md). An agent's admins who are
    not in the team see that it is lent into one, not to whom. A team it is shared with that
    `viewer` is not in is "a team elsewhere", with only how many of its agents wait."""
    in_teams = [g.agent for g in conn.grants.all() if g.agent.workspace.is_team]
    if not in_teams and not out.team_shares:
        return out
    mine = workspaces.user_workspace_slugs(viewer)
    if any(t.team not in mine for t in out.team_shares):
        out = out.model_copy(update={"team_shares": [
            t if t.team in mine else TeamShareOut(team=teams.ELSEWHERE, name=f"a team {teams.ELSEWHERE}",
                                                  waiting_count=t.waiting_count, tool_classes=t.tool_classes)
            for t in out.team_shares]})
    if not in_teams:
        return out
    hidden = {a.slug for a in in_teams if a.workspace_id not in mine}
    if not hidden:
        return out
    label = f"an agent {teams.ELSEWHERE}"

    def scrub(v):
        if isinstance(v, str):
            for slug in sorted(hidden, key=len, reverse=True):
                v = v.replace(slug, label)
            return v
        if isinstance(v, dict):
            return {k: scrub(x) for k, x in v.items()}
        if isinstance(v, list):
            return [scrub(x) for x in v]
        return v

    return ConnectionOut(**scrub(out.model_dump()))


def _out_raw(conn: Connection, *, usable: bool, granted_from: str | None = None, facts=None,
             replaced=None) -> ConnectionOut:
    lent = granted_from is not None
    pairs = rcpt.device_reasons(conn, facts=facts)
    return ConnectionOut(
        id=conn.pk, provider=conn.provider, title=services.audience_title(conn.provider, conn.app.audience),
        workspace=conn.app.workspace_id, workspace_name=conn.app.workspace.display_name,
        account_label=conn.account_label, instance_url=conn.instance_url, scopes=conn.scopes.split(),
        reaches=_reaches(conn),
        needs_reconnect=conn.needs_reconnect, usable=usable, missing_scopes=_missing_scopes(conn),
        state=conn.state, statement=_statement(conn, lent=lent), holders=_holders(conn, lent=lent),
        waiting=[WaitingOut(agent=w["agent"], runner=w["runner"]) for w in rcpt.waiting(conn, pairs=pairs)
                 if w["agent"] or not lent],
        owner_key_replaced=not lent and conn.pk in (replaced or ()),
        server_use=conn.server_use, server_reachable=rcpt.server_reachable(conn),
        provider_calls=_switch_shown(conn),
        unreachable=[UnreachableOut(**u) for u in rcpt.unreachable(conn, pairs=pairs, facts=facts)],
        needs_update=[] if lent else [NeedsUpdateOut(**n) for n in rcpt.needs_update(conn, pairs=pairs, facts=facts)],
        my_machines=[] if lent else _my_machines(conn),
        statement_v=sharing.statement_v(conn),
        v3_ready=not lent and sharing.v3_ready(conn, pairs=pairs, facts=facts),
        expires_at=conn.expires_at,
        owner_turns_only=conn.owner_turns_only,
        connected_at=conn.created_at,
        last_used_at=conn.last_used_at,
        connected_by_email=((conn.connected_by.email or conn.connected_by.get_username())
                            if conn.connected_by is not None else ""),
        granted_from=granted_from,
        # Agent-owned, not itself a shared row. Callers prefetch `grants__agent`.
        shared_with=(sorted(g.agent.slug for g in conn.grants.all())
                     if conn.agent_id and not lent else []),
        agent_tools=([] if lent else
                     [AgentToolsOut(agent=g.agent.slug, tool_classes=list(g.tool_classes or []))
                      for g in sorted(conn.grants.all(), key=lambda g: g.agent.slug)
                      if g.agent_id != conn.agent_id]),
        team_shares=([] if lent else
                     [TeamShareOut(**t, waiting_count=len(t["waiting"])) for t in sharing.team_shares(conn)]),
    )


def _disconnected(conn: Connection, by) -> DisconnectOut:
    outcome = services.disconnect(conn, by=by)
    return DisconnectOut(outcome=outcome, machine_revokes=outcome == "revoking" and bool(rcpt.revokers(conn)))


def _start_url(request: HttpRequest, provider: str, workspace: str) -> str:
    # Absolute: the CLI prints it for a person to open, far from any page.
    return f"{base_url()}{reverse('connections_start', args=[provider, workspace])}"


def _callback_url(request: HttpRequest, provider: str, workspace: str) -> str:
    # The address the provider will call back: canopy's public one, never this request's
    # host (an MCP call runs in-process, where that is `localhost`).
    return f"{base_url()}{reverse('connections_callback', args=[provider, workspace])}"


def _provider_or_404(provider: str) -> type[providers.Provider]:
    try:
        return providers.get_class(provider)
    except providers.UnknownProvider:
        raise HttpError(404, "unknown provider") from None


# ---- a person's own ------------------------------------------------------------

@router.get("/", response=ConnectionsOut, summary="My connections")
@gate("self")
def my_connections(request: HttpRequest) -> ConnectionsOut:
    """The services I can connect to, and the accounts I have connected.

    A provider lists once per workspace of mine that has set it up (connect with
    that workspace's app), or once as not set up. Never calls the provider, so
    it is cheap to read on every visit to Settings. Whether a grant still works
    shows as `needs_reconnect`, which the next real use of it keeps up to date;
    one in a workspace I have left is listed with `usable` false, to disconnect;
    one missing a scope its app now asks for lists it in `missing_scopes`."""
    rows = (services.connections_for(("user", request.user.pk))
            .select_related("connected_by", "app__workspace").prefetch_related(_GRANTS))
    readable = services.readable_workspaces(request.user)
    facts = rcpt.facts_for(rows)
    replaced = rcpt.owner_keys_replaced(rows)
    return ConnectionsOut(providers=_person_provider_rows(request.user),
                          connections=[_out(c, usable=c.app.workspace_id in readable and not c.expired, facts=facts,
                                            replaced=replaced, viewer=request.user)
                                       for c in rows],
                          temporary=[TemporaryAccessOut(id=t.pk, provider=t.provider, workspace=t.app.workspace_id,
                                                        agent=t.agent.slug if t.agent else None,
                                                        for_app=t.for_app, for_app_title=_app_title(t.for_app),
                                                        account_label=t.account_label,
                                                        expires_at=t.expires_at, renews=bool(t.refresh_token))
                                     for t in temporary.mine(request.user)],
                          own_agent=_own_agent(request.user))


def _own_agent(user) -> OwnAgentOut | None:
    agent = agent_logins.of_login(user)
    return None if agent is None else OwnAgentOut(slug=agent.slug, name=agent.name, workspace=agent.workspace_id or "")


def _app_title(for_app: str) -> str | None:
    """The name of the workspace app a grant is for (`TemporaryAccess.for_app`), while it is installed."""
    target = declarations.share_target("app", for_app) if for_app else None
    return target.title if target is not None else None


def _choices_out(c: choices.Choices, user: Any) -> ConnectionChoicesOut:
    mine = (getattr(user, "email", "") or "").strip().lower() or None
    return ConnectionChoicesOut(signin_path=c.signin_path, gmail_mode=c.gmail_mode,
                                browser_signins=[BrowserSigninOut(provider=p.name, title=p.title,
                                                                  must_be=mine if p.browser_account_switch else None,
                                                                  switch_account=p.browser_account_switch)
                                                 for p in providers.browser_signins()],
                                extension_ids=list(settings.BROWSER_EXTENSION_IDS or []))


@router.get("/choices", response=ConnectionChoicesOut, summary="How my apps reach outside systems")
@gate("self")
def get_connection_choices(request: HttpRequest) -> ConnectionChoicesOut:
    """My choices in Settings → Connections, "Your apps on this computer": the same for the extension's panel
    and a canopy tab."""
    return _choices_out(choices.of(request.user), request.user)


@router.patch("/choices", response=ConnectionChoicesOut, summary="Change how my apps reach outside systems")
@gate("self", setting=True)
def set_connection_choices(request: HttpRequest, payload: ConnectionChoicesIn) -> ConnectionChoicesOut:
    """Change what is sent; the rest is kept. A page's `canopy.mode.set` writes `gmail_mode` here too."""
    try:
        return _choices_out(choices.update(request.user, signin_path=payload.signin_path,
                                           gmail_mode=payload.gmail_mode), request.user)
    except choices.Invalid as exc:
        raise ProblemError(422, "Not a choice", detail=str(exc), members={"error": "invalid_choice"}) from None


@router.delete("/temporary/{access_id}", response=TemporaryEndedOut, summary="End access I lent or allowed for a while")
@gate("self", setting=True)
def end_temporary(request: HttpRequest, access_id: uuid.UUID) -> TemporaryEndedOut:
    """End it now and revoke it at the provider. Needs no passkey: ending access only takes it away.
    Only my own: someone else's id is a 404."""
    row = get_object_or_404(TemporaryAccess.objects.select_related("app"), pk=access_id, user=request.user)
    return TemporaryEndedOut(outcome=temporary.end(row, by=request.user))


#: Word for word the same whether the id names nothing or someone's own connection.
_NOT_VISIBLE = ("no connection of yours has this id: it does not exist, or it is private to the person or agent it "
                "belongs to (only that person, or an admin of that agent, can see it: ask them)")


def _visible(request: HttpRequest, connection_id: uuid.UUID) -> Connection:
    # Mine, or an agent's I administer; anyone else's id is a 404 (never probed).
    conn = (Connection.objects.select_related("app__workspace", "agent", "user").filter(pk=connection_id).first())
    if conn is None or not sharing.visible(conn, request.user):
        raise HttpError(404, _NOT_VISIBLE)
    return conn


def _refuse_unless_its_admin(request: HttpRequest, slug: str) -> None:
    """403 with who may, for an agent the caller can see and does not administer. Asked before the connection is
    looked up, so it says nothing about whether that exists or is lent. An agent they cannot see passes here
    and gets the 404 that names neither."""
    try:
        agent = agent_for_read(request, slug)
    except HttpError:
        return
    if not agent.is_admin(request.user):
        who = f"{agent.owner.email} or another admin of {agent.slug}" if agent.owner_id else f"an admin of {agent.slug}"
        raise HttpError(403, "this action requires the agent's owner or an admin: which tools a connection gives "
                             f"{agent.slug} is set by {who}, on a connection of their own. Ask them")


@router.post("/{provider}/request", response=ConnectionCallOut, exclude_unset=True,
             summary="A screen's call to a provider, through the signed-in person's session")
# A session only; the surface's own read gate decides who may open it (`member` on an app).
@gate("member", kind="action",
      viewer_write="a member who may open a screen makes the calls it declared, with their own account or the "
                   "agent's its admin approved for that screen")
def request_connection_call(request: HttpRequest, provider: str, payload: ConnectionCallIn) -> dict:
    """Make one call a dynamic view or an app page declared, and return the provider's status and JSON body.

    Only a person signed in here: a personal access token or OAuth token is refused 403 `session_required`.
    A provider's refusal is a 200 here with its own `status`. A refusal of the call itself is a problem
    whose `error` says why and whose `detail` is a sentence to show: `not_connected`, `server_use_off`,
    `ambiguous`, `not_declared`, `not_allowed`, `provider_not_supported`, `needs_approval`, `needs_operation`,
    `rate_limited`, `provider_rate_limited` (Salesforce is limiting calls: `retry_after` and `limits` when it
    said them), `session_ended`, `scope_added` (the app now asks for a permission the viewer's hour lacks),
    `request_too_large`, `response_too_large`, `response_unreadable`,
    `provider_unavailable`. Salesforce's own count of the org's API use comes back as `limits`.

    With `browser_token` (the viewer chose the Dimagi Canopy extension in Settings → Connections) the call runs on
    that token alone (with `browser_extra`, what the extension sent beside it), checked by the provider to be the
    viewer's own account and this workspace's, and kept nowhere:
    `browser_not_chosen` when they chose canopy-web, `wrong_account` when it is someone else's or another org's.
    On that pathway a refusal carries `signin_path: "extension"` instead of a `connect_url`.

    `GET query/<locator>` is a query's next page (the locator from its `nextRecordsUrl`), covered by the
    screen's `GET query`. `POST composite/batch` (`{batchRequests: [{method, url, richInput?}], haltOnError?}`,
    at most 25, each `url` under `/services/data/<version>/`) and `composite/sobjects` (`POST`/`PATCH`
    `{records, allOrNone?}`, `DELETE ?ids=…`, `GET composite/sobjects/<type>?ids=…&fields=…`; at most 200
    records) are checked call by call, or record by record, as if each were made alone, and each write in
    them spends one of the lease's writes."""
    try:
        return call_service.call(request, provider, payload)
    except services.ConnectionError as exc:
        raise problem_for_call(exc) from None


@router.post("/operations", response=ConnectionOperationOut,
             summary="A lease on writing from one screen, through the signed-in person's session")
# A session only; the surface's own read gate decides who may open it (`member` on an app).
@gate("member", kind="ephemeral-credential",
      viewer_write="a member who may open a screen may write what it declared; this lease only limits how much")
def open_connection_operation(request: HttpRequest, payload: ConnectionOperationIn) -> dict:
    """Open the lease every write from this screen must name as `operation_id`.

    canopy-web can't verify a click. The page around the screen checks for one before it asks; a script
    that reaches this route with the person's session gets a lease too. What the lease does is limit how
    far that goes: only what this screen declared, at most 500 writes, for this person, this screen and
    this revision. It ends 120 seconds after its last write, or after it opened if there is none, and in
    any case 10 minutes after it opened. A screen whose only writes are Drive label changes on the
    viewer's own Google account gets 20000 writes, 15 minutes idle and an hour (`max_writes`,
    `idle_seconds`, `hard_limit_seconds` say which). Each write is still checked against the declaration, so on a page
    behind the screen's latest revision it must fit both, and `writes` lists only what both hold.

    Only a person signed in here: a personal access token or OAuth token is refused 403
    `session_required`. `writes` lists only what can be written now: an `as: shared` line appears only while
    its agent's admin has approved all that entry asks and the account can be used. 403 `not_declared` when
    the screen declares no writes; when none can be made yet, the refusal saying why (`needs_approval`,
    `server_use_off`, `ambiguous`, `not_connected`); 429 `rate_limited` past 60 in a minute. Whoever can't
    open the screen gets its own 404."""
    try:
        return call_service.open_operation(request, payload.surface.model_dump())
    except services.ConnectionError as exc:
        raise problem_for_call(exc) from None


def _shareable(request: HttpRequest, connection_id: uuid.UUID) -> Connection:
    # An agent's that I administer. Someone else's id is a 404, so ids cannot be probed; my own
    # person's connection gets told why it can't be.
    conn = _visible(request, connection_id)
    if conn.agent_id is None:
        raise _not_shareable("A person's own connection can't serve other people's screens; only an agent's can.")
    return conn


def _not_shareable(why: str) -> ProblemError:
    return ProblemError(422, "This can't be shared", detail=why, members={"error": "not_shareable"})


@router.get("/{connection_id}/surface-shares", response=SurfaceSharesOut,
            summary="The projects and apps whose screens may use an agent's connection")
@gate("agent-admin")
def list_surface_shares(request: HttpRequest, connection_id: uuid.UUID) -> SurfaceSharesOut:
    """Each project or app sharing this agent's connection: what was approved of it, what its screens
    declare now beyond that (`pending_reads`, `pending_writes`), and whether that has stopped them
    (`needs_approval`). `title` is null for one that no longer exists. Only the agent's admins: anyone
    else's id is a 404; a person's own connection, which is never shared, is a 422."""
    conn = _shareable(request, connection_id)
    return SurfaceSharesOut(shares=[SurfaceShareOut(**services.surface_share_state(s))
                                    for s in conn.surface_shares.select_related("connection__agent").order_by("pk")])


@router.get("/{connection_id}/surface-shares/preview", response=SurfaceSharePreviewOut,
            summary="What approving a project's or app's screens would approve")
@gate("agent-admin")
def preview_surface_share(request: HttpRequest, connection_id: uuid.UUID, kind: Literal["project", "app"],
                          ref: str) -> SurfaceSharePreviewOut:
    """The project's or app's name, and every line its screens declare of this agent now: what to show the
    person, and what they send back to approve. `ref` is a project's id or an app's `<workspace>/<key>`. A
    project covers all its views. 422 `not_shareable` as for approving. Only the agent's admins: anyone
    else's id is a 404."""
    conn = _shareable(request, connection_id)
    try:
        return SurfaceSharePreviewOut(**services.surface_share_preview(conn, kind, ref))
    except ValueError as exc:
        raise _not_shareable(str(exc)) from None
    except services.ConnectionError as exc:
        raise problem_for_call(exc) from None


@router.post("/{connection_id}/surface-shares", response=SurfaceShareOut,
             summary="Let a project's or app's screens use an agent's connection")
@gate("agent-admin", setting=True, step_up=True)
def approve_surface_share(request: HttpRequest, connection_id: uuid.UUID, payload: SurfaceShareIn) -> SurfaceShareOut:
    """Approve what this project or app declares of the agent, and let its screens use this connection: anyone
    who can open one of them then acts as the agent's account, within what was approved. Send back the
    lines the preview showed as `expected_reads` and `expected_writes`. canopy-web reads the declaration
    here and stores that; if it is not what was seen, 409 `declaration_changed` and nothing changes.
    Approving again replaces what was approved. A screen that later declares more stops until someone
    does; one that declares less goes on working.

    `ref` is a project's id (each of its views is covered) or an app's `<workspace>/<key>`. A view in no
    project can't be covered. The share does nothing until the connection's own switch for canopy-web is
    on. 422 `not_shareable` for a person's connection, a lend with limits, or a project or app outside
    the agent's workspace; 409 `revoking` while it is being disconnected.

    Always needs a fresh passkey check at a browser: a token is refused 403 `browser_session_required`,
    since whoever wrote a screen must not be able to approve it with a token alone. Only the agent's
    admins: anyone else's id is a 404."""
    conn = _shareable(request, connection_id)
    # After the admin check: a non-admin gets 404, never a step-up prompt.
    stepup.require_recent_step_up(request)
    try:
        share = services.share_with_surface(conn, payload.kind, payload.ref,
                                            expected_reads=[line.model_dump() for line in payload.expected_reads],
                                            expected_writes=[line.model_dump() for line in payload.expected_writes],
                                            by=request.user)
    except ValueError as exc:
        raise _not_shareable(str(exc)) from None
    except services.ConnectionError as exc:
        raise problem_for_call(exc) from None
    return SurfaceShareOut(**services.surface_share_state(share))


@router.delete("/{connection_id}/surface-shares/{share_id}", response={204: None},
               summary="Stop a project's or app's screens using an agent's connection")
@gate("agent-admin", setting=True)
def stop_surface_share(request: HttpRequest, connection_id: uuid.UUID, share_id: int) -> Status:
    """Those screens stop using this connection at once. No passkey: giving up access is always easy. Only
    the agent's admins: anyone else's id is a 404."""
    conn = _shareable(request, connection_id)
    share = get_object_or_404(ConnectionSurfaceShare.objects.select_related("connection__agent"), pk=share_id,
                              connection=conn)
    services.stop_surface_share(share, by=request.user)
    return Status(204, None)


@router.get("/{connection_id}/share", response=ShareStateOut, summary="What sharing a connection needs")
@gate("self")
def get_share_state(request: HttpRequest, connection_id: uuid.UUID) -> ShareStateOut:
    """Everything the owner's browser needs to share a connection: its sealed
    envelopes (only their recipients can open them), the signed statement in
    force, the owner's key, every machine the owner could seal it to (each with
    the agent that admits it, or marked `mine`) and the endorsements to check
    them by. Only the person whose vault key it is sealed to: anyone else who can
    see it gets 403 `not_the_owner_key`; 409 `revoking` while it is being
    disconnected."""
    conn = _visible(request, connection_id)
    try:
        return ShareStateOut(**sharing.share_state(conn, request.user))
    except WireError as exc:
        raise problem_for_wire(exc) from None


@router.put("/{connection_id}/share", response=ConnectionOut, summary="Share a connection")
@gate("self", setting=True, step_up=True)
def share_connection(request: HttpRequest, connection_id: uuid.UUID, payload: ShareIn) -> ConnectionOut:
    """Store the owner's signed grant statement (which agents it is lent to, and
    whether it is used on their own computers) and the envelope their browser
    re-sealed to the machines it allows; the connection becomes `active`.
    canopy-web opens nothing to do this, and can open the envelope afterwards only
    if the statement names it (`canopy_web`, the "Project screens and apps" box).
    It checks the signer is the owner
    (403 `not_the_owner_key`), the signature (422 `bad_signature`), that the
    version moves forward (409 `statement_stale`), that every agent added is one
    the owner administers (403 `not_an_admin`) in the app's workspace (422
    `agent_outside_workspace`), that listed computers are the owner's own (422
    `not_your_machine`), that an agent's statement lists the agent (422
    `statement_missing_owner_agent`), that `expect` is what is stored (409
    `zk_value_changed`), that it is sealed only to the owner and allowed machines
    (422 `foreign_reader`) and that its writer MACs are the owner's (422
    `bad_writer_sig`). From a browser this needs a fresh passkey check. An agent's
    own login, while its agent test key is on, shares only its own connection, lent to
    nobody (it may name canopy-web), and with no passkey, from anywhere
    (`login_test_key.may_share_own_connection`; 403 `not_a_person` /
    `share_too_broad` otherwise)."""
    from apps.agents.credentials import login_test_key  # noqa: PLC0415 — beside the agents gates import

    conn = _visible(request, connection_id)
    # After the visibility check: someone who cannot see it gets 404, never a step-up prompt.
    if not login_test_key.is_person(request.user):
        try:
            login_test_key.may_share_own_connection(request, conn, payload.statement)
        except login_test_key.NotAPerson as exc:
            raise ProblemError(exc.status, "Not shared", detail=str(exc), members={"error": exc.code}) from exc
    elif stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    try:
        conn = sharing.share(conn, user=request.user, **payload.model_dump())
    except WireError as exc:
        raise problem_for_wire(exc) from None
    conn = (Connection.objects.select_related("connected_by", "app__workspace", "agent")
            .prefetch_related(_GRANTS).get(pk=conn.pk))
    usable = (conn.app.workspace_id in services.readable_workspaces(request.user) if conn.user_id
              else services.agent_connection_usable(conn))
    return _out(conn, usable=usable, viewer=request.user)


@router.put("/{connection_id}/grants/{agent}/tools", response=ConnectionOut,
            summary="Which MCP tools an agent a connection is lent to is given")
@gate("self", setting=True)
def set_grant_tools(request: HttpRequest, connection_id: uuid.UUID, agent: str,
                    payload: ToolClassesIn) -> ConnectionOut:
    """Set the classes of the connection's MCP tools that `agent`, which it is lent to, is given in its turns
    (`read`, `change`, `delete`, `reach`). Needs a viewer who may see the
    connection and administers that agent; no passkey, because the classes are a guardrail the agent's harness
    enforces, not the limit (the connection's scopes are). 403, saying who may, when the viewer can see `agent`
    and does not administer it, whatever the connection; 404 when it is not lent to `agent`, or the viewer
    may not see the connection or `agent`; 422 `bad_tool_classes`. Recorded `grant_tools_changed`."""
    _refuse_unless_its_admin(request, agent)
    conn = _visible(request, connection_id)
    grant = (ConnectionGrant.objects.select_related("agent__workspace")
             .filter(connection=conn, agent__slug=agent).exclude(agent_id=conn.agent_id).first())
    if grant is None or not rcpt.administered(request.user, [grant.agent]):
        # One answer for "not lent to it" and "not yours to change", so a hidden team agent's slug is not confirmed.
        raise HttpError(404, f"this connection is not lent to an agent called '{agent}' that you administer")
    try:
        classes = mcp_catalog.clean_classes(payload.tool_classes)
    except ValueError as exc:
        raise ProblemError(422, "Not tool classes", detail=str(exc), members={"error": "bad_tool_classes"}) from None
    if classes != list(grant.tool_classes or []):
        grant.tool_classes = classes
        grant.save(update_fields=["tool_classes"])
        services.record_grant_tools_changed(services.Subject.of(conn), grant.agent, by=request.user,
                                            classes=",".join(classes) or "none")
    conn = (Connection.objects.select_related("connected_by", "app__workspace", "agent")
            .prefetch_related(_GRANTS).get(pk=conn.pk))
    usable = (conn.app.workspace_id in services.readable_workspaces(request.user) if conn.user_id
              else services.agent_connection_usable(conn))
    return _out(conn, usable=usable, viewer=request.user)


@router.put("/{connection_id}/teams/{team}/tools", response=ConnectionOut,
            summary="Which MCP tools a team a connection is shared with is given")
@gate("self", setting=True)
def set_team_tools(request: HttpRequest, connection_id: uuid.UUID, team: str,
                   payload: ToolClassesIn) -> ConnectionOut:
    """Set the classes of the connection's MCP tools that the agents of `team`, which it is shared with, are
    given: the team share's own (what an agent lent through it later starts with) and each grant made through
    it now. Needs a viewer who may see the connection, is in the team and administers each of those agents; no
    passkey, as for one agent (`set_grant_tools`). 404 when it is not shared with `team` or the viewer may not
    change it, 422 `bad_tool_classes`. Recorded `grant_tools_changed` per agent."""
    conn = _visible(request, connection_id)
    ts = ConnectionTeamShare.objects.select_related("team").filter(connection=conn, team_id=team).first()
    grants = list(ConnectionGrant.objects.select_related("agent__workspace")
                  .filter(connection=conn, via_team_id=team).exclude(agent_id=conn.agent_id))
    if (ts is None or team not in workspaces.user_workspace_slugs(request.user)
            or len(rcpt.administered(request.user, [g.agent for g in grants])) != len(grants)):
        # One answer for "not shared with it" and "not yours to change", so a team is not confirmed to outsiders.
        raise HttpError(404, f"this connection is not shared with a team called '{team}' that you are in and "
                             "whose agents you all administer")
    try:
        classes = mcp_catalog.clean_classes(payload.tool_classes)
    except ValueError as exc:
        raise ProblemError(422, "Not tool classes", detail=str(exc), members={"error": "bad_tool_classes"}) from None
    ts.tool_classes = classes
    ts.save(update_fields=["tool_classes"])
    subject = services.Subject.of(conn)
    for grant in grants:
        if classes != list(grant.tool_classes or []):
            grant.tool_classes = classes
            grant.save(update_fields=["tool_classes"])
            services.record_grant_tools_changed(subject, grant.agent, by=request.user,
                                                classes=",".join(classes) or "none")
    conn = (Connection.objects.select_related("connected_by", "app__workspace", "agent")
            .prefetch_related(_GRANTS).get(pk=conn.pk))
    usable = (conn.app.workspace_id in services.readable_workspaces(request.user) if conn.user_id
              else services.agent_connection_usable(conn))
    return _out(conn, usable=usable, viewer=request.user)


@router.delete("/{connection_id}/grants/{agent}", response=ConnectionOut,
               summary="Take an agent off a connection lent to it")
@gate("self", setting=True)
def remove_connection_grant(request: HttpRequest, connection_id: uuid.UUID, agent: str) -> ConnectionOut:
    """Stop lending a connection to `agent`, at once: canopy-web hands it to that agent no more, and its
    machines are taken out of the stored sign-in. No passkey: canopy-web may always give less than the signed
    statement allows, and that statement may still name the agent until the owner next shares; a share that
    names it again is refused (409 `agent_removed`) unless it adds it again on purpose. The person whose
    connection it is, or an admin of `agent`. 404 when it is not lent to `agent` or the viewer may not take it
    off (one answer, so a team's agent is not confirmed); 409 `through_team` when it has it through a team the
    connection is still shared with (take the team off); 409 `revoking` while it is being disconnected.
    Recorded `grant_revoked`."""
    conn = _visible(request, connection_id)
    try:
        sharing.remove_agent(conn, user=request.user, slug=agent)
    except WireError as exc:
        if exc.status == 404:
            raise HttpError(404, "Not Found") from None
        raise problem_for_wire(exc) from None
    return _after_change(request, conn)


@router.delete("/{connection_id}/teams/{team}", response=ConnectionOut,
               summary="Take a team off a connection shared with it")
@gate("self", setting=True)
def remove_connection_team(request: HttpRequest, connection_id: uuid.UUID, team: str) -> ConnectionOut:
    """Stop sharing a connection with `team`, at once: the team share goes, and so does every lend made through
    it (its agents, and any that have left it since), as `DELETE …/grants/{agent}` does for one. No passkey.
    Only someone in the team; 404 when it is not shared with `team` or the viewer is not in it (one answer, so a
    team is not confirmed to outsiders); 409 `revoking`. Recorded `team_unshared` and `grant_revoked` per agent."""
    conn = _visible(request, connection_id)
    try:
        sharing.remove_team(conn, user=request.user, team=team)
    except WireError as exc:
        if exc.status == 404:
            raise HttpError(404, "Not Found") from None
        raise problem_for_wire(exc) from None
    return _after_change(request, conn)


def _after_change(request: HttpRequest, conn: Connection) -> ConnectionOut:
    conn = (Connection.objects.select_related("connected_by", "app__workspace", "agent")
            .prefetch_related(_GRANTS).get(pk=conn.pk))
    usable = (conn.app.workspace_id in services.readable_workspaces(request.user) if conn.user_id
              else services.agent_connection_usable(conn))
    return _out(conn, usable=usable, viewer=request.user)


@router.post("/{connection_id}/server-use", response=ConnectionOut, summary="Stop canopy-web using a connection")
@gate("self", setting=True)
def set_server_use(request: HttpRequest, connection_id: uuid.UUID, payload: ServerUseIn) -> ConnectionOut:
    """Turn off canopy-web's use of a connection, so screens and apps can no longer act as this account:
    canopy-web removes itself from the stored sign-in. Mine, or an agent's I administer (anyone else's
    id is a 404). No passkey: giving up access is always easy. Already off changes nothing. 422 when
    `on` is true (turning it on goes through Share, where it is part of the signed statement); 409
    `needs_share` when the connection is shared, since removing canopy-web then needs a new signed
    statement (share it again without canopy-web); 409 `revoking` while it is being disconnected."""
    conn = _visible(request, connection_id)
    if payload.on:
        raise ProblemError(422, "Turning it on goes through Share",
                           detail="Choose \"Project screens and apps\" when you share the connection.",
                           members={"error": "use_share"})
    try:
        conn = sharing.turn_off_server_use(conn, user=request.user)
    except WireError as exc:
        raise problem_for_wire(exc) from None
    conn = (Connection.objects.select_related("connected_by", "app__workspace", "agent")
            .prefetch_related(_GRANTS).get(pk=conn.pk))
    usable = (conn.app.workspace_id in services.readable_workspaces(request.user) if conn.user_id
              else services.agent_connection_usable(conn))
    return _out(conn, usable=usable, viewer=request.user)


@router.delete("/{connection_id}", response=DisconnectOut, summary="Disconnect one of my connections")
@gate("self", setting=True)
def disconnect_mine(request: HttpRequest, connection_id: uuid.UUID) -> DisconnectOut:
    """Disconnect it: it leaves every list at once and is handed to no machine.
    canopy-web's own key, where it is sealed to it, ends it at the provider now
    (`outcome` `revoked`). Otherwise a cloud box that holds it (`machine_revokes`) or
    canopy-web's retries revoke it and it is then deleted (`revoking`). With nothing to
    revoke it, or another connection of the account needing the sign-in, it is deleted
    at once (`deleted`).

    Only my own: someone else's id is a 404, not a 403, so ids cannot be probed."""
    conn = get_object_or_404(Connection.objects.exclude(state=Connection.REVOKING), pk=connection_id,
                             user=request.user)
    return _disconnected(conn, request.user)


# ---- an agent's ------------------------------------------------------------------

@agents_router.get("/{slug}/connections", response=ConnectionsOut,
                   summary="An agent's connections, its own and shared with it")
@gate("agent-admin")
def agent_connections(request: HttpRequest, slug: str) -> ConnectionsOut:
    """What this agent can act as: connections it owns, and ones lent to it by
    another agent or a person (`granted_from` names the owner), and the providers
    its own workspace has set up, which are what it connects with. Its own works
    only while it is in the workspace whose app made it: one made before the agent
    moved is listed with `usable` false. A lent one works only while its grant is in
    force (`usable` false otherwise). A connect still waiting on its owner's passkey is listed
    with `unfinished` true, so its admins can finish it (Share) before the sweep removes it: until
    then the agent isn't connected. Only the agent's admins can see them."""
    agent = agent_for_admin(request, slug)
    unfinished = set(Connection.objects.unfinished().filter(agent=agent).values_list("pk", flat=True))
    own = (services.connections_for(("agent", agent.pk))
           .select_related("connected_by", "agent", "app__workspace")
           .prefetch_related(_GRANTS))
    granted = (Connection.objects.filter(grants__agent=agent).exclude(state=Connection.REVOKING)
               .select_related("connected_by", "agent", "user", "app__workspace")
               .prefetch_related(_GRANTS)
               .order_by("provider", "account_label", "pk").distinct())
    facts = rcpt.facts_for([*own, *granted])
    in_force = rcpt.lent_in_force(agent, granted)
    replaced = rcpt.owner_keys_replaced(own)
    return ConnectionsOut(
        providers=_agent_provider_rows(agent),
        connections=([_out(c, usable=services.agent_connection_usable(c), facts=facts, replaced=replaced,
                             viewer=request.user, unfinished=c.pk in unfinished) for c in own]
                     + [_out(c, usable=c.pk in in_force, granted_from=_lent_by(c), facts=facts, viewer=request.user)
                        for c in granted]),
    )


@agents_router.delete("/{slug}/connections/{connection_id}", response=DisconnectOut,
                      summary="Disconnect an agent's connection")
@gate("agent-admin", setting=True, step_up=True)
def disconnect_agent_connection(request: HttpRequest, slug: str, connection_id: uuid.UUID) -> DisconnectOut:
    """Stop this agent using this connection; agents it is lent to lose it too. `outcome`
    says whether it was revoked, will be, or its copy was deleted at once, as for a
    person's. From a browser this needs a fresh passkey check."""
    agent = agent_for_admin(request, slug)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    conn = get_object_or_404(Connection.objects.exclude(state=Connection.REVOKING), pk=connection_id,
                             agent=agent)
    return _disconnected(conn, request.user)


# ---- my CLI, on my own enrolled computer -------------------------------------------

def _plain_pat(request: HttpRequest) -> bool:
    """A personal access token authenticated this request, over REST.

    An allowlist, not "not a browser": a route handing out sealed credentials and
    an app secret must not answer whatever else is not a browser. An MCP tool call
    runs as the caller's PAT but puts the answer in a model's context; an
    OAuth-grant PAT is a connector's (Claude's) token, also a model's; a caller
    token speaks for a turn. All refused."""
    if getattr(request, "via_mcp", False) or getattr(request, "auth_method", None) != kinds.PAT:
        return False
    kind = kinds.kind_of(getattr(request, "auth_credential", None))
    return kind is not None and kind.name == kinds.PAT


def _my_machine(request: HttpRequest) -> RunnerDeviceKey:
    # A plain PAT, then a device proof by one of my own enrolled machines.
    if not _plain_pat(request):
        raise ProblemError(403, "A personal access token is required",
                           detail="Use the CLI (`canopy login`) on your enrolled computer.",
                           members={"error": "token_route_needs_pat"})
    try:
        return proofs.proving_machine(request, request.user)
    except WireError as exc:
        raise problem_for_wire(exc) from None


def _ambiguous_members(request: HttpRequest, p: type[providers.Provider], workspace: str | None) -> dict:
    where = sorted({c.app.workspace_id for c in services.person_connections(request.user, p.name,
                                                                             workspace=workspace)})
    out: dict = {"workspaces": where}
    if len(where) > 1:
        out["detail"] = (f"Your {p.title} is connected in more than one workspace ({', '.join(where)}); pick "
                         "one with `?workspace=<slug>` (`--workspace <slug>` in the CLI).")
    return out


@me_router.get("/{provider}/material", response=ConnectionMaterialOut,
               summary="My connection's sealed envelopes and app client, for my own computer (CLI)")
# a read: no write kind (the route-gate lint refuses one on a GET)
@gate("self", step_up="a person's own machine; PAT and device proof only")
def my_connection_material(request: HttpRequest, provider: str, workspace: str | None = None) -> ConnectionMaterialOut:
    """What my enrolled computer needs to use the account I connected: the sealed
    envelopes (only machines they are sealed to can open them), my signed grant
    statement, and the app's client id and secret to refresh with. Never a token.
    Each envelope's writer MAC is bound to the digest it replaces: for the refresh
    envelope that is `sealed_digest`, for the access envelope the SHA-256 (hex) of the
    stored `access_sealed` (empty string when there is none yet).

    Needs a personal access token over REST (403 `token_route_needs_pat` for a
    browser session, an MCP call, an OAuth connector's token or a caller token)
    and a device proof (`DPoP`) by one of my own enrolled computers (401
    `device_proof_required` without one; 403 `machine_not_enrolled` for any other
    key: enroll it with `canopy vault device --enroll`). The computer must be one
    the connection's `Use on my computers` lists (403 `not_on_my_computers`).
    `?workspace=` picks one when I connected in several (409 `ambiguous` lists them
    in `workspaces`). 409 `not_connected` when there is none (or it is not shared
    yet, or being disconnected), `needs_reconnect` when its refresh token is dead,
    and `waiting` when this computer may use it but holds no copy yet."""
    p = _provider_or_404(provider)
    key = _my_machine(request)
    try:
        conn = services.connection_for_person(request.user, p.name, workspace=workspace or None)
    except services.ConnectionError as exc:
        members = _ambiguous_members(request, p, workspace or None) if exc.code == "ambiguous" else {}
        detail = members.pop("detail", None)
        raise problem_for(exc, title=p.title, owner="Your", detail=detail, **members) from None
    try:
        return ConnectionMaterialOut(**tokens.material(conn, key, client=request.headers.get(CLIENT_HEADER, "")))
    except WireError as exc:
        raise problem_for_wire(exc) from None


def _my_connection(request: HttpRequest, connection_id: uuid.UUID) -> tuple[Connection, RunnerDeviceKey]:
    # My own connection (anyone else's id is a 404), on one of my listed computers.
    key = _my_machine(request)
    conn = get_object_or_404(Connection.objects.select_related("app", "user"), pk=connection_id,
                             user=request.user)
    try:
        tokens.admits_my_computer(conn, key)
    except WireError as exc:
        raise problem_for_wire(exc) from None
    return conn, key


@me_router.post("/{connection_id}/refresh-lease", response=LeaseOut,
                summary="Take the refresh lease on my connection (CLI)")
@gate("self", kind="ephemeral-credential", step_up="a person's own machine; PAT and device proof only")
def take_my_refresh_lease(request: HttpRequest, connection_id: uuid.UUID, payload: LeaseIn) -> LeaseOut:
    """Take the one refresh lease (60 s; send `lease_id` to renew the one I hold)
    before refreshing my connection at the provider on my own computer. 409
    `lease_held` with `retry_after` while another machine holds it: wait for its new
    access token instead of refreshing too. Renew on `ttl_seconds`, not
    `expires_at`. PAT and device proof as for the material."""
    conn, key = _my_connection(request, connection_id)
    try:
        return LeaseOut(**tokens.take_lease(conn, key, payload.lease_id))
    except WireError as exc:
        raise problem_for_wire(exc) from None


@me_router.delete("/{connection_id}/refresh-lease/{lease_id}", response={204: None},
                  summary="Give up the refresh lease on my connection (CLI)")
@gate("self", kind="ephemeral-credential", step_up="a person's own machine; PAT and device proof only")
def release_my_refresh_lease(request: HttpRequest, connection_id: uuid.UUID, lease_id: uuid.UUID) -> Status:
    """Release the refresh lease this computer holds; harmless when it holds none."""
    conn, key = _my_connection(request, connection_id)
    tokens.release_lease(conn, key, lease_id)
    return Status(204, None)


@me_router.put("/{connection_id}/sealed", response=WriteBackOut,
               summary="Write back my connection's refreshed envelopes (CLI)")
@gate("self", kind="ephemeral-credential", step_up="a person's own machine; PAT and device proof only")
def write_back_my_connection(request: HttpRequest, connection_id: uuid.UUID, payload: WriteBackIn) -> WriteBackOut:
    """Store the access token my computer just minted, sealed to exactly who may open
    the connection now (and the refresh token, when it rotated), against the
    `sealed_digest` read. 409 `lease_lost`, `zk_value_changed`, `revoking`; 422
    `foreign_reader`, `zk_rewrap_required`, `bad_writer_sig`. Only after this
    succeeds is the token used."""
    conn, key = _my_connection(request, connection_id)
    try:
        digest = tokens.write_back(conn, device_key=key, **payload.model_dump())
    except WireError as exc:
        raise problem_for_wire(exc) from None
    return WriteBackOut(sealed_digest=digest)


@me_router.post("/{connection_id}/reconnect-required", response={204: None},
                summary="Report my connection's refresh refused (CLI)")
@gate("self", kind="ephemeral-credential", step_up="a person's own machine; PAT and device proof only")
def my_connection_reconnect_required(request: HttpRequest, connection_id: uuid.UUID,
                                     payload: ReconnectRequiredIn) -> Status:
    """The provider refused the refresh made under `lease_id`. `invalid_grant` marks
    the connection `needs_reconnect` (connect it again) and ends the lease; any other error is
    only noted. `detail` is recorded with it. 409 `lease_lost` unless this computer holds the lease."""
    conn, key = _my_connection(request, connection_id)
    try:
        tokens.mark_reconnect_required(conn, key, payload.lease_id, payload.error, payload.detail)
    except WireError as exc:
        raise problem_for_wire(exc) from None
    return Status(204, None)


# ---- a workspace's apps ----------------------------------------------------------

def _connection_count(app: ConnectionApp | None) -> int:
    if app is None:
        return 0
    # Annotated by the list (one query for every provider); a saved row counts its own.
    n = getattr(app, "n_connections", None)
    return app.connections.exclude(state=Connection.REVOKING).count() if n is None else n


def _app_out(request: HttpRequest, slug: str, cls: type[providers.Provider],
             app: ConnectionApp | None, audience: str = "") -> ConnectionAppOut:
    # Never the secret: `has_secret` only.
    return ConnectionAppOut(
        provider=cls.name, audience=audience, title=services.audience_title(cls.name, audience),
        configured=app is not None and providers.for_app(app).is_configured(),
        registers_itself=bool(cls.register_url),
        client_id=app.client_id if app is not None else "",
        # Readable, not merely stored: one the key can no longer open is not a secret.
        has_secret=bool(app is not None and app.client_secret),
        options=dict(app.options) if app is not None else {},
        scopes=list(app.extra_scopes) if app is not None else [],
        scope_choices=[ScopeChoiceOut(scope=k, label=v) for k, v in cls.scope_choices.items()],
        option_fields=[OptionFieldOut(name=f.name, label=f.label, kind=f.kind, required=f.required,
                                      default=f.default, help=f.help) for f in cls.option_fields],
        locked_options=list(cls.locked_options),
        callback_url=_callback_url(request, cls.name, slug),
        connection_count=_connection_count(app),
        shared_with_children=bool(app is not None and app.shared_with_children),
        inherited_from=_inherited_from(slug, cls.name, audience)
        if app is None or not providers.for_app(app).is_configured() else None,
        updated_at=app.updated_at if app is not None else None,
        configured_by_email=((app.configured_by.email or app.configured_by.get_username())
                             if app is not None and app.configured_by is not None else ""),
    )


def _inherited_from(slug: str, provider: str, audience: str) -> str | None:
    """The ancestor whose shared app serves this workspace for `audience`, when it has none of its own."""
    try:
        app = services.app_serving(slug, provider, audience=audience)
    except services.NotConfigured:
        return None
    return app.workspace_id if app.workspace_id != slug else None


def _app_row(slug: str, provider: str, audience: str) -> ConnectionApp | None:
    return (ConnectionApp.objects.select_related("configured_by")
            .filter(workspace_id=slug, provider=provider, audience=audience).first())


def _audience_or_problem(cls: type[providers.Provider], audience: str) -> str:
    try:
        return services.check_audience(cls.name, audience)
    except services.ConnectionError as exc:
        raise problem_for(exc, title=cls.title, owner="This workspace's") from None


@workspaces_router.get("/{workspace}/connection-apps", response=ConnectionAppsOut,
                       summary="A workspace's connection apps")
@gate("integrations")
def list_connection_apps(request: HttpRequest, workspace: str) -> ConnectionAppsOut:
    """The OAuth client this workspace uses for each provider people and agents
    connect to (Salesforce, ...), set up or not: its client id, whether a secret
    is saved (never the secret), its settings and chosen scopes, the callback URL
    to register at the provider, and how many connections it holds. Workspace
    admins only."""
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    # A removed app is hidden at once; it lingers only for its revoking rows' holders.
    live = ~Q(connections__state=Connection.REVOKING)
    rows = {(a.provider, a.audience): a for a in ConnectionApp.objects.select_related("configured_by")
            .filter(workspace=ws, removed_at__isnull=True)
            .annotate(n_connections=Count("connections", filter=live))}
    return ConnectionAppsOut(apps=[_app_out(request, ws.slug, c, rows.get((c.name, aud)), aud)
                                   for c in providers.CLASSES.values() for aud in (c.audiences or ("",))])


@workspaces_router.put("/{workspace}/connection-apps/{provider}", response=ConnectionAppOut,
                       summary="Set up or change a workspace's connection app")
@gate("integrations", setting=True, step_up=True)
def configure_connection_app(request: HttpRequest, workspace: str, provider: str,
                             payload: ConnectionAppIn, audience: str = "") -> ConnectionAppOut:
    """Save this workspace's OAuth client for `provider`. A blank `client_secret`
    keeps the saved one; send a new one to rotate it (existing connections keep
    working). `options` merge over the saved settings; `scopes` replaces the
    chosen list. While accounts are connected with the app, its client id and
    its `locked_options` (Salesforce: its login URL) cannot change: 409
    `app_locked`; remove the app to switch. Adding a scope does not change
    existing connections: each lists it in `missing_scopes` until reconnected.
    `shared_with_children` lets the workspaces below use it for their people's
    own screens when they have no app of their own.
    `audience` says which app: Google has one for people and one for agents
    (`?audience=people` or `?audience=agents`, required for it), each with its own
    OAuth client; a provider with one app takes none.
    400 `invalid_app` says what was refused. From a browser this needs a fresh
    passkey check. Workspace admins only."""
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    # After the permission check: a non-admin gets 404/403, never a step-up prompt.
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    cls = _provider_or_404(provider)
    audience = _audience_or_problem(cls, audience)
    try:
        app = services.configure_app(ws, cls.name, audience=audience, client_id=payload.client_id,
                                     client_secret=payload.client_secret, options=payload.options,
                                     scopes=payload.scopes, shared_with_children=payload.shared_with_children,
                                     by=request.user)
    except services.ConnectionError as exc:
        raise problem_for(exc, title=cls.title, owner="This workspace's") from None
    return _app_out(request, ws.slug, cls, app, audience)


@workspaces_router.delete("/{workspace}/connection-apps/{provider}", response={204: None},
                          summary="Remove a workspace's connection app")
@gate("integrations", setting=True, step_up=True)
def remove_connection_app(request: HttpRequest, workspace: str, provider: str, audience: str = "") -> Status:
    """Remove this workspace's OAuth client for `provider`: hidden at once. Every
    account connected with it is disconnected — people's and agents' — and agents
    it was shared with lose it; the app is deleted once the machines holding them
    have revoked them (or seven days pass). Removing an app that is
    not set up is harmless. `audience` names which of Google's two apps (people
    or agents). A workspace cannot be deleted while it has apps.
    From a browser this needs a fresh passkey check. Workspace admins only; not
    an MCP tool."""
    ws = workspace_for(request.user, workspace, perms.INTEGRATIONS)
    # After the permission check: a non-admin gets 404/403, never a step-up prompt.
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    cls = _provider_or_404(provider)
    app = _app_row(ws.slug, cls.name, _audience_or_problem(cls, audience))
    if app is not None:
        services.remove_app(app, by=request.user)
    return Status(204, None)
