"""A site acting for a user reaches `site ∩ user` — never the user's whole canopy.

A `DelegatedToken` is what a host site's widget (or its server) holds when
one of its visitors turned out to be an existing canopy user
(`contact_api.contact_token`, `assurance=host_signed`), and what canopy's own
widget mints for itself (`/api/embed/token`). Authenticating it as the user on EVERY
route would let a token handed to ace-web for a person read their chats in any
workspace, change workspace settings, mint PATs — anything they can do anywhere
in canopy. The site only needs its own agents' chat.

So the token reaches the intersection of two things:

* **the user's own rights** — unchanged, every view still applies them; and
* **what the SITE may do** — two limits, both enforced here:

  1. *Which surface* (`reaches`): the embed API, the chat-session API, and a
     read-only view of the harness turns/sessions/runners that hosts show as
     "what is the agent doing". Anything else answers 403 from the middleware,
     before a view runs, naming the rule. A token minted for ONE workspace app
     framed on the site (`app_scope`, `/embed/app`) reaches that app's own use
     routes instead, and nothing else (`reaches_app`).
  2. *Which agents* (`offered_agent_ids`): only the agents the site's OWN
     registration offers, which are in that registration's one workspace. A
     session, turn or runner belonging to any other agent is 404 — the same
     answer a stranger gets, so a site cannot even learn it exists. When the
     site BOUND the arrival to one agent (a page that chose its agent, the
     signed `canopy_agent` claim), that one agent and no other (`offered_for`).

Only when the TOKEN is the identity. When canopy's own session cookie already
signed the request in (canopy embedding its own widget, same-origin), the person
at the browser is who is acting and the surface limit does not apply — but the
agent limit still does, because the widget is still speaking as the site.

The surface list is the complete set of calls canopy-widget, canopy-client and
ace-web make with this token, read from their source — ace-web's
server (`apps/canopy/client.py`: create/send/stop, turns by id, unclaimable,
transcript) and frontend (`frontend/src/canopy/api.ts`: runners, sessions feed,
turns list, turn events). A host that needs more asks for it here, by name.
"""
from __future__ import annotations

import re

#: `(methods, path)` — None means any method. Matched against `path_info` (no
#: script prefix), in both the flat form and the tenant form `/api/w/<ws>/…`.
_SURFACE: list[tuple[frozenset[str] | None, re.Pattern]] = [
    (None, re.compile(r"^/api/embed/")),
    (None, re.compile(r"^/api/(?:w/[^/]+/)?canopy-sessions(?:/|$)")),
    # Read-only: what the agent is doing, for a host's "active runs" view and
    # for a host's server following a run it started. Never enqueue, cancel or
    # anything on a runner — those speak for canopy's fleet, not for a visitor.
    (frozenset({"GET", "HEAD"}),
     re.compile(r"^/api/(?:w/[^/]+/)?harness/(?:turns|sessions|runners)(?:/|$)")),
]

#: The one websocket a delegated token may open: its chat's live stream.
#: Matched on the path's END, because behind a script prefix (`/canopy` on
#: labs) the ASGI path can carry it.
_WS_SURFACE = re.compile(r"(?:^|/)ws/canopy-sessions/[0-9a-fA-F-]+/?$")


def reaches(method: str, path: str) -> bool:
    """Whether a site's delegated token may be used on this route at all."""
    method = (method or "").upper()
    return any(
        (methods is None or method in methods) and pattern.match(path or "")
        for methods, pattern in _SURFACE
    )


#: An app-scoped token's routes (`DelegatedToken.app_scope`, minted for one app framed on a host site
#: by `POST /api/embed/app-token`): what drawing that app's member pages needs, and nothing more —
#: read the app, query, run an action (one, in bulk, or many new records), a record's history, upload or open a file, and
#: the one project's tasks it declares. Never drafts, setup, grants, links, AI or any other app.
#: `(methods, path after /api/workspace-apps/<ws>/<key>)`.
_APP_SURFACE: list[tuple[frozenset[str], re.Pattern]] = [
    (frozenset({"GET", "HEAD"}), re.compile(r"^$")),
    (frozenset({"GET", "HEAD"}), re.compile(r"^/query$")),
    (frozenset({"POST"}), re.compile(r"^/actions/[a-z][a-z0-9_]{0,39}(?:/(?:bulk|create-many))?$")),
    (frozenset({"POST"}), re.compile(r"^/opened$")),
    (frozenset({"GET", "HEAD"}), re.compile(r"^/records/\d+/history$")),
    (frozenset({"POST"}), re.compile(r"^/files$")),
    (frozenset({"GET", "HEAD"}), re.compile(r"^/files/\d+$")),
    (frozenset({"GET", "HEAD"}), re.compile(r"^/tasks$")),
    (frozenset({"POST"}), re.compile(r"^/tasks/actions/[a-z][a-z0-9_]{0,39}$")),
]
#: Query parameters an app-scoped token never sends: a draft's test copy, or a page previewed as a visitor.
_APP_REFUSED_QUERY = ("draft", "as_public")


def reaches_app(method: str, path: str, scope: str, query=None) -> bool:
    """Whether an APP-SCOPED token (`scope` = "<workspace>/<key>") may be used on this route: only that
    one app's own use routes (`_APP_SURFACE`), live only, in the flat or the tenant form of the path —
    and in the tenant form only under the app's own workspace."""
    workspace, _, key = (scope or "").partition("/")
    if not workspace or not key:
        return False
    if any((query or {}).get(name) for name in _APP_REFUSED_QUERY):
        return False
    m = re.match(r"^/api/(?:w/([^/]+)/)?workspace-apps/([^/]+)/([^/]+)(/.*)?$", path or "")
    if m is None:
        return False
    tenant, ws, app_key, rest = m.group(1), m.group(2), m.group(3), m.group(4) or ""
    if ws != workspace or app_key != key or (tenant is not None and tenant != workspace):
        return False
    method = (method or "").upper()
    return any(method in methods and pattern.match(rest) for methods, pattern in _APP_SURFACE)


def app_refusal(path: str, scope: str) -> str:
    return (
        f"not_delegable: this token draws the app {scope} framed on a site, and reaches only that "
        f"app's own pages' calls — {path} is outside it."
    )


def reaches_ws(path: str) -> bool:
    return bool(_WS_SURFACE.search(path or ""))


def refusal(path: str) -> str:
    return (
        f"not_delegable: a site's token acts for its visitor only in that site's "
        f"chat — {path} is outside it. Sign in to canopy to use it directly."
    )


def offered_agent_ids(app, *, user=None, own_panel: bool = False) -> set | None:
    """The agents this acting site may reach, or None when no site is acting.

    None is "no limit from this rule", not "nothing": a browser session or a
    PAT is the person themself, and their own ACL is the whole answer. An empty
    set is a site offering nothing, which reaches nothing.

    Scoped to the registration's own workspace as well as its agent list —
    `set_agents` already refuses a foreign agent, so this is defence in depth
    against a row written some other way.
    """
    if app is None:
        return None
    from apps.tokens.models import AppCredentialAgent

    listed = set(
        AppCredentialAgent.objects.filter(app=app, agent__workspace_id=app.workspace_id)
        .values_list("agent_id", flat=True)
    )
    if own_panel and user is not None and getattr(user, "is_authenticated", False):
        # canopy's own panel: also every agent of a workspace the person is in. The
        # site's list says what it offers in ITS workspace; elsewhere nothing narrower is
        # set, so a workspace's agents are on offer (the person's own access still decides
        # each conversation, as it does on /sessions).
        from apps.agents.models import Agent  # noqa: PLC0415 — this module imports no models (loaded by the token middleware and socket auth); same as AppCredentialAgent above
        from apps.workspaces import services as wsvc  # noqa: PLC0415 — as above

        listed |= set(Agent.objects.filter(workspace_id__in=wsvc.user_workspace_slugs(user))
                      .exclude(workspace_id=app.workspace_id).values_list("pk", flat=True))
        listed |= _guest_app_agent_ids(user)
    return listed


def _guest_app_agent_ids(user) -> set:
    """For a GUEST (docs/architecture/access.md § App members): the agents of a workspace they are only a guest of
    that have an entry for an app their scope names — what that app's chat panel offers them. The access list
    still decides whether any of them answers (`turn_context`)."""
    from apps.agents import app_entries  # noqa: PLC0415 — as above: this module imports no models at load
    from apps.agents.models import Agent  # noqa: PLC0415 — as above
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as above

    out: set = set()
    for workspace, scope in wsvc.guest_scopes(user).items():
        keys = set((scope or {}).get("apps") or {})
        if not keys:
            continue
        for agent in Agent.objects.filter(workspace_id=workspace).only("pk", "interface"):
            if keys & set(app_entries.entries(agent.interface).values()):
                out.add(agent.pk)
    return out


def acting_app(request):
    """The site acting on this request, if any — only ever from the token."""
    return getattr(request, "delegated_app", None)


def offered_for(request) -> set | None:
    """The agents this request's site may drive: its allow-list, narrowed to the
    one agent its token is bound to, if it is. None for no acting site."""
    return narrowed(offered_agent_ids(acting_app(request), user=getattr(request, "user", None),
                                      own_panel=getattr(request, "own_panel", False)),
                    getattr(request, "bound_agent_id", None))


def narrowed(offered: set | None, bound_agent_id) -> set | None:
    """`offered` cut to the token's bound agent — empty if the site no longer
    offers it (unbinding by un-listing must not widen to the whole list)."""
    if offered is None or not bound_agent_id:
        return offered
    return offered & {bound_agent_id}


def turn_agent_id(turn):
    """The agent a turn belongs to: its own, or its chat session's."""
    if turn.agent_id:
        return turn.agent_id
    session = turn.chat_session if turn.chat_session_id else None
    return session.agent_id if session is not None else None
