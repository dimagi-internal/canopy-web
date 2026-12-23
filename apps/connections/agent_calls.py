"""An agent's own call to a provider, made by canopy-web while the agent's run is going.

For a provider with no MCP servers an agent can use (Salesforce: its hosted ones need another kind of app and may be
billed), canopy's own tools are routes (`api_salesforce`), and every one of them ends here. So an agent's Salesforce
costs a run no process, and what a lend allows is checked by the server on every call made here, not by the harness.
A box still stages the connection's token for scripts (`canopy cred connection-token`), and that token can do whatever
its scopes allow, so the classes hold for these tools and are not a wall around the account.

Who is calling is the server's own answer, never the caller's: the login canopy-web issued for a turn that is running
now and isn't confined (`turn_asker.serving_turn`). A run asked for by someone who doesn't run the agent reaches
canopy as that person, only to read (`caller_tokens.reading_run`): it uses the agent's account too, only to read. Which account: the one the person who started the turn lent it
for a while, else the agent's own connection, else the one lent to it (`services.connection_for_agent`), the same
order a box uses. Then the allowlist (`calls`), the classes, and `call_service.send`, the path a screen's calls take,
so limits, one renewal on a 401 and the audit are the same. A write is an Event naming the run.
"""
from __future__ import annotations

from dataclasses import dataclass

from apps.harness import caller_tokens, turn_asker

from . import access_sources, call_service, mcp_catalog, mcp_manifest, server_key, server_tokens, services, temporary


@dataclass(frozen=True)
class RunSurface:
    """What the audit names as where a call came from: the run."""
    ref: str
    kind: str = "run"
    revision: int | None = None


@dataclass(frozen=True)
class Caller:
    """A running turn of an agent, and the account it uses for one provider."""
    user: object
    agent: object
    turn: object
    source: access_sources.AccessSource
    classes: tuple[str, ...]
    account_label: str
    #: `own`, `lent`, or `person`: lent for a while by whoever started the run.
    whose: str
    #: Whose admin can put the connection right: the agent that holds it, or a person's name for it.
    held_by: str


def caller(request, provider: str) -> Caller:
    user = request.user
    turn = turn_asker.serving_turn(user, session_login_live=True)
    reads_only = turn is None
    if reads_only:
        turn = caller_tokens.reading_run(user, getattr(request, "auth_credential", None))
    agent = turn_asker.turn_agent(turn) if turn is not None else None
    if agent is None or not (reads_only or agent.is_own_login(user)):
        raise services.ConnectionError("not_in_a_run", "Only an agent, inside a run that is going now and isn't "
                                                       "confined to a caller, can use this.")
    title = access_sources.title(provider)

    def may(classes) -> tuple[str, ...]:
        return tuple(c for c in classes if c == "read" or not reads_only)

    row = temporary.for_turn(agent, provider, turn)
    if row is not None:
        return Caller(user, agent, turn, access_sources.GrantSource(row, provider, agent.workspace_id),
                      may(mcp_catalog.CLASSES), row.account_label, "person", "the person who started this run")
    try:
        conn = services.connection_for_agent(agent, provider, turn=turn)
    except services.NotConnected:
        raise services.NotConnected(f"{agent.slug} has no {title} connection. An admin of {agent.slug} can connect one "
                                    f"on its page, or lend it another agent's.") from None
    own = conn.agent_id == agent.pk
    return Caller(user, agent, turn, access_sources.ConnectionSource(conn), may(mcp_manifest.classes_for(agent, conn)),
                  conn.account_label, "own" if own else "lent",
                  conn.agent.slug if conn.agent_id else "the person who lent it")


def _class_of(method: str, kind: str) -> str:
    if kind == "read":
        return "read"
    return "delete" if method == "DELETE" else "change"


def check_class(who: Caller, cls: str) -> None:
    if cls in who.classes:
        return
    title = access_sources.title(who.source.provider)
    given = ", ".join(who.classes) or "nothing"
    raise services.ConnectionError("tool_not_given", f"The {title} account lent to {who.agent.slug} is lent for: "
                                                     f"{given}. This needs {cls}; an admin of {who.agent.slug} can "
                                                     f"allow it on the connection's page.")


def call(who: Caller, method: str, path: str, query: dict | None = None, body=None, *,
         allow_duplicates: bool = False):
    """The provider's JSON body, for one allowed call. A refusal by the provider is `provider_refused`, in its own
    words, so a tool can't take it for an answer."""
    provider = who.source.provider
    plan = call_service.plan_call(provider, method, path, query, body, allow_duplicates=allow_duplicates)
    check_class(who, _class_of(plan.matched.rule.method, plan.matched.rule.kind))
    try:
        out = call_service.send(who.source, who.user, RunSurface(str(who.turn.pk)), plan, operation_id=None, as_="agent")
    except services.ConnectionError as exc:
        raise _said_to_an_agent(exc, who) from None
    except server_key.Unavailable:
        raise services.ConnectionError("try_again", "canopy-web can't open this connection right now; try again in a "
                                                    "moment.") from None
    if not 200 <= out["status"] < 300:
        raise services.ConnectionError("provider_refused", _refusal(provider, out))
    return out["body"]


def _refusal(provider: str, out: dict) -> str:
    body = out.get("body")
    said = [f"{e.get('message', '')} ({e['errorCode']})" if e.get("errorCode") else str(e.get("message", ""))
            for e in (body if isinstance(body, list) else [body]) if isinstance(e, dict)]
    words = "; ".join(w for w in said if w) or out.get("text") or "it gave no reason"
    return f"{access_sources.title(provider)} refused this ({out['status']}): {words[:1500]}"


def _said_to_an_agent(exc: services.ConnectionError, who: Caller) -> services.ConnectionError:
    """`server_tokens` says what is wrong with a connection; who can put it right depends on whose it is."""
    title = access_sources.title(who.source.provider)
    fixer = who.held_by if who.whose == "person" or who.held_by.startswith("the ") else f"An admin of {who.held_by}"
    fixer = fixer[0].upper() + fixer[1:]
    if isinstance(exc, server_tokens.ServerUseOff):
        why = {"no_key": "This canopy-web isn't set up to use connections itself.",
               "limited": f"It was lent with limits, so canopy-web can't use it. {fixer} can lend it without them.",
               }.get(exc.why, f"{fixer} can turn on canopy-web using it, on the connection's page.")
        return services.ConnectionError(exc.code, f"canopy-web can't use the {title} account {who.account_label}. {why}")
    if getattr(exc, "what", "") or exc.code == "session_ended":
        what = getattr(exc, "what", "") or f"The {title} account {who.account_label} has ended."
        return services.ConnectionError(exc.code, f"{what} {fixer} can connect it again.")
    return exc
