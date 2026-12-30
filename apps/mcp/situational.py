"""Put the canopy tools that fit the caller's situation where the model always sees them.

Claude Code defers an MCP server's tools behind its tool search once their definitions
outgrow a share of the context, and canopy-web publishes over a thousand: in a full
turn the agent sees bare names and no description. What it always sees is the server's
`instructions` from `initialize` (the client puts them in the system prompt, deferred
tools or not). So, per connection, this middleware:

* works out the turn the connection is for, from its own credential (`request_turn`):
  a caller token's turn, the turn a per-turn agent login serves, the newest turn of the
  chat a chat key names, or the `X-Canopy-Parent-Turn` the plugin sends when it names a
  live turn this login is running (`access.own_turn_session`) — never a turn the caller
  merely claims;
* reads its situations from the one registry (`apps/harness/situations.py`), keeps the
  tools this credential may call, and writes them into `initialize`'s instructions, ahead
  of a short orientation (`instructions_for`);
* marks the same tools `_meta["anthropic/alwaysLoad"]` in `tools/list`, which Claude
  Code reads as "never defer this one", and gives every registry tool its
  `anthropic/searchHint`, so a search for the person's words finds it.

The instructions and the listing are read once per connection. A cloud turn's
`claude -p` connects once per turn, so they are that turn's; a laptop session outlives
its first turn, which is why the caller envelope carries the same block
(`situational_tools`) and the plugin's prompt hook prints it on every prompt.
"""
from __future__ import annotations

import logging
import uuid

from asgiref.sync import sync_to_async
from fastmcp.server.dependencies import get_access_token, get_http_headers
from fastmcp.server.middleware import Middleware, MiddlewareContext

from apps.tokens import kinds

logger = logging.getLogger(__name__)

#: Claude Code: a tool listed with this `_meta` key true is never deferred behind tool search.
ALWAYS_LOAD = "anthropic/alwaysLoad"
#: Claude Code: extra words its tool search matches a tool by.
SEARCH_HINT = "anthropic/searchHint"

#: Said to every connection, after the situational block (which goes first, so a client
#: that truncates long instructions never cuts it).
ORIENTATION = (
    "canopy-web is canopy itself as tools: the board, sessions, turns, runners, schedules, mail, "
    "Slack and every REST route. Most are deferred: find one with tool search, by what you want to do. "
    "In an agent turn, `who_is_asking` with your turn_id says who asked and what you may do for them."
)

#: The credentials a situation is worked out for: an agent's or a person's own login (a PAT,
#: an OAuth token, a per-turn login) and a turn's caller token. Never an act-as-you or a
#: host-grant token: those are a person's, borrowed for a narrow purpose.
_RESOLVED_METHODS = frozenset({kinds.PAT, kinds.CALLER_TOKEN})


def _claims() -> dict:
    try:
        tok = get_access_token()
    except Exception:  # noqa: BLE001 — no request in scope
        return {}
    return (tok.claims or {}) if tok is not None else {}


def _uuid(raw) -> str:
    try:
        return str(uuid.UUID(str(raw or "").strip()))
    except ValueError:
        return ""


def request_turn(claims: dict):
    """The turn this MCP request is made for, proven by its credential, or None.
    Synchronous: it reads the database."""
    from django.contrib.auth import get_user_model  # noqa: PLC0415 — models load with a call

    from apps.harness.models import Turn  # noqa: PLC0415 — apps load after the MCP server imports this

    related = ("agent", "chat_session", "chat_session__agent", "initiator_user")
    if claims.get("auth_method") == kinds.CALLER_TOKEN:
        tid = _uuid(claims.get("turn_id"))
        return Turn.objects.select_related(*related).filter(pk=tid).first() if tid else None
    if claims.get("auth_method") != kinds.PAT or claims.get("user_id") is None:
        return None
    user = get_user_model().objects.filter(pk=claims["user_id"], is_active=True).first()
    if user is None:
        return None
    # A per-turn (or, on a laptop, per-session) agent login: the turn it serves now.
    from apps.harness import turn_asker  # noqa: PLC0415 — apps load after the MCP server imports this

    turn_asker.remember(user, {"type": claims.get("credential_type") or "pat", "id": claims.get("token_id"),
                               "label": claims.get("token_label") or ""})
    turn = turn_asker.serving_turn(user, session_login_live=True)
    if turn is not None:
        return Turn.objects.select_related(*related).filter(pk=turn.pk).first()
    headers = get_http_headers() or {}
    # The chat a chat key names (a key is minted for one session's turn and handed only to it).
    from apps.mcp.chat_scope import current_chat_session  # noqa: PLC0415 — apps load after the MCP server imports this

    session = current_chat_session()
    if session is not None:
        return (Turn.objects.select_related(*related).filter(chat_session=session)
                .order_by("-created_at").first())
    # The parent turn the plugin names — believed only when it is a live turn this very
    # login is running (`own_turn_session`), which a header alone cannot make true.
    tid = _uuid(headers.get("x-canopy-parent-turn"))
    if tid:
        from apps.canopy_sessions import access  # noqa: PLC0415 — apps load after the MCP server imports this

        if access.own_turn_session(user, tid) is not None:
            return Turn.objects.select_related(*related).filter(pk=tid).first()
    return None


def situational_tools(claims: dict) -> list:
    """The registry's tools for the request's turn (`situations.SituationalTool`), before
    filtering by what the credential may call. [] when no turn is known. Synchronous."""
    from apps.harness import situations  # noqa: PLC0415 — apps load after the MCP server imports this
    from apps.slack.location import location_of  # noqa: PLC0415 — apps load after the MCP server imports this

    if claims.get("auth_method") not in _RESOLVED_METHODS:
        return []
    turn = request_turn(claims)
    if turn is None:
        return []
    cs = turn.chat_session if turn.chat_session_id else None
    from apps.canopy_sessions import child_signals, reopened  # noqa: PLC0415 — as `location_of`

    facts = situations.facts_of_turn(turn, slack=location_of(cs) if cs is not None else None,
                                     managing=child_signals.is_managing(cs), reports=not reopened.by_others(cs))
    return situations.tools_for(situations.situations(facts))


def instructions_for(tools) -> str:
    """The `initialize` instructions: the situational tools first, then the orientation."""
    if not tools:
        return ORIENTATION
    lines = ["In this conversation you can use these canopy-web tools (load one with tool search "
             "by its name when it is deferred):"]
    lines += [f"- {t.name}: when {t.use_when}." for t in tools]
    return "\n".join(lines) + "\n\n" + ORIENTATION


async def _callable(tools, claims: dict) -> list:
    """`tools` narrowed to what this credential may call and is shown (`turn_scope`)."""
    from . import turn_scope  # noqa: PLC0415 — the scoping rules, read not repeated
    from .server import mcp  # noqa: PLC0415 — the server imports this module

    if not tools:
        return []
    try:
        lean = await sync_to_async(turn_scope.lean_listing, thread_sensitive=True)(
            claims if claims.get("auth_method") == kinds.CALLER_TOKEN else None)
    except Exception:  # noqa: BLE001 — as the listing: never refused for this
        lean = False
    if lean:
        tools = [t for t in tools if turn_scope.lean_page_tool(t.name)]
    if claims.get("auth_method") != kinds.CALLER_TOKEN:
        return tools
    kept = []
    for t in tools:
        tool = None
        if claims.get("read_only"):
            try:
                tool = await mcp.get_tool(t.name)
            except Exception:  # noqa: BLE001 — unknown is "not a read"
                tool = None
        if turn_scope._allowed(t.name, claims, tool):
            kept.append(t)
    return kept


async def _resolve() -> list:
    claims = _claims()
    try:
        tools = await sync_to_async(situational_tools, thread_sensitive=True)(claims)
        return await _callable(tools, claims)
    except Exception:  # noqa: BLE001 — a hint never costs a connection
        logger.warning("situational tools could not be worked out", exc_info=True)
        return []


def _with_instructions(result, text: str):
    if result is None:
        return result
    if isinstance(result, dict):
        return {**result, "instructions": text}
    return result.model_copy(update={"instructions": text})


class SituationalToolsMiddleware(Middleware):
    async def on_initialize(self, context: MiddlewareContext, call_next):
        result = await call_next(context)
        tools = await _resolve()
        return _with_instructions(result, instructions_for(tools))

    async def on_discover(self, context: MiddlewareContext, call_next):
        result = await call_next(context)
        tools = await _resolve()
        return _with_instructions(result, instructions_for(tools))

    async def on_list_tools(self, context: MiddlewareContext, call_next):
        from apps.harness import situations  # noqa: PLC0415 — apps load after the MCP server imports this

        listed = await call_next(context)
        now = {t.name for t in await _resolve()}
        out = []
        for tool in listed:
            entry = situations.BY_NAME.get(tool.name)
            if entry is None:
                out.append(tool)
                continue
            meta = dict(tool.meta or {})
            if entry.search_hint:
                meta[SEARCH_HINT] = entry.search_hint
            if tool.name in now:
                meta[ALWAYS_LOAD] = True
            out.append(tool.model_copy(update={"meta": meta}))
        return out
