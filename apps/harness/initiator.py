"""Who asked for a turn, and how sure we are — one shape for every channel.

RECORD-ONLY: nothing here changes what a turn may do yet.
It exists so the rest can: an agent cannot act for someone, and a tool cannot be
limited to someone, until every turn says who that someone is.

**Why one shape.** Before this, "who" was scattered and partial. `enqueued_by`
was the only field, and the generic enqueue endpoint stamped it with the CALLER
— so an email posted by a runner was recorded as "launched by" whoever paired
that runner, not by the stranger who wrote it. An email sender lived untyped in
`origin_ref["from"]`; a schedule said nothing about the person who set it up; a
contact on the widget left no trace on the turn at all. A consumer asking "who
is this for?" had to know every channel's private convention.

**Why assurance travels with it.** "Alice" from a signed-in browser, "Alice" by
a host's signature, and "Alice" by an email with no DKIM are three different
claims. The access policy (a later phase) must be able to treat them
differently, and the agent should be told which one it has.

**`unknown` is a real value, and a test fails if production produces it.** A
default that guessed would be worse than no field: every consumer would read a
confident answer that nobody established.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.contrib.auth import get_user_model

from apps.agents.models import Agent
from apps.common.views_debug import is_minted
from apps.workspaces import request_memo

# --- kind: WHAT asked --------------------------------------------------------
USER = "user"          # a canopy account
CONTACT = "contact"    # someone canopy knows who is not a member (apps/contacts)
SYSTEM = "system"      # canopy itself — a schedule firing, a drill
AGENT = "agent"        # another agent dispatching work
UNKNOWN = "unknown"    # nobody established it; see the module docstring

KINDS = (USER, CONTACT, SYSTEM, AGENT, UNKNOWN)

# --- assurance: HOW we know --------------------------------------------------
# Users. Ordered roughly strongest-first, but deliberately not ranked here: what
# each is worth is the access policy's call, per agent, not this module's.
SESSION = "session"            # signed in to canopy in this very request
PAT = "pat"                    # a personal access token (a machine acting as its owner)
RUNNER_KEY = "runner-key"      # a runner's own token, bought with its approved device key
PRIVATE_RUNNER_KEY = "private-runner-key"  # its owner's direct session, signed in with their
                               # OWN private runner's device key
DELEGATED = "delegated"        # a token minted FOR the user by an app (the widget)
HOST_SIGNED = "host_signed"    # a host site signed for its visitor; canopy resolved
                               # them to an existing account (a weaker claim — not "verified")
SLACK_LINKED = "slack_linked"  # a Slack user linked by signing in to canopy
SLACK_EMAIL = "slack_email"    # a Slack member matched to a canopy user by profile email
APPROVAL = "approval"          # a person approved an item whose work this is
INTERNAL = "internal"          # canopy started it; see `accountable` for the human
#: `Turn.origin_ref` key: who WROTE the turn's words when it was not the person it runs for, `{"name", "agent"}`
#: (`agent` is a slug, or absent). Written by the server alone (`services.enqueue_turn` drops a caller's copy).
#: It decides who a line is shown and announced as from, and it only ever refuses: the turn's access is the person's,
#: but its words are not theirs (`written_by`).
WRITTEN_BY = "written_by"

# Contacts carry their own grade from `Contact.AUTH_*` (dmarc, dkim, spf, none,
# app_secret, app_signed, app_signed_origin) — the same ladder, not a copy.


@dataclass(frozen=True)
class Initiator:
    """One turn's asker. Construct with the helpers below, not directly."""

    kind: str
    via: str
    assurance: str
    user: Any = None       # the canopy user (kind=user), or the ACCOUNTABLE one (kind=system)
    contact: Any = None    # kind=contact
    agent_slug: str = ""   # kind=agent
    written_by: dict | None = None  # who wrote the words, when not `user` (`by_agent`, `BY_CANOPY`)
    reads_for: int | None = None    # the one person the turn it goes on with was scoped to (`repeat.limited`)

    def fields(self) -> dict:
        """The `Turn` columns this initiator writes."""
        return {
            "initiator_kind": self.kind,
            "initiator_via": self.via[:64],
            "initiator_assurance": self.assurance[:32],
            "initiator_user": self.user if getattr(self.user, "pk", None) else None,
            "initiator_contact": self.contact if getattr(self.contact, "pk", None) else None,
            "initiator_agent": self.agent_slug[:64],
        }


def for_user(user, *, via: str, assurance: str) -> Initiator:
    if not getattr(user, "is_authenticated", False):
        return unknown(via=via)
    return Initiator(USER, via, assurance, user=user)


def for_contact(contact, *, via: str) -> Initiator:
    if contact is None:
        return unknown(via=via)
    # The contact's OWN grade — what its mail server or its host could prove —
    # rather than a flat "contact". An spf-only emailer and a host-signed widget
    # visitor are both contacts and are not the same claim.
    #
    # THIS arrival's grade (`last_auth_result`), never the high-water mark
    # (`auth_result`). The turn is one message, and the question is whether THAT
    # message was forged: an address that passed DMARC last month says nothing
    # about a spoof of it today. Reading the best-ever grade here stamped a
    # forged message `dmarc` whenever its victim had once been verified.
    grade = getattr(contact, "last_auth_result", "") or "none"
    return Initiator(CONTACT, via, grade, contact=contact)


def system(*, via: str, accountable=None) -> Initiator:
    """canopy started it. `accountable` is the person behind it, where there is
    one — a schedule's creator — so a later phase can bound the turn by them."""
    user = accountable if getattr(accountable, "is_authenticated", False) else None
    return Initiator(SYSTEM, via, INTERNAL, user=user)


def for_agent(agent_slug: str, *, via: str) -> Initiator:
    return Initiator(AGENT, via, INTERNAL, agent_slug=agent_slug)


def by_agent(agent) -> dict:
    """`Initiator.written_by` for words an agent's session wrote; with no agent in that session, the session's."""
    return {"name": agent.name or agent.slug, "agent": agent.slug} if agent is not None else {"name": "A session"}


#: `Initiator.written_by` for words canopy wrote on a turn that runs for a person.
BY_CANOPY = {"name": "Canopy"}


def written_by(turn) -> dict | None:
    """Who wrote `turn`'s words when it was not the person it runs for (`WRITTEN_BY`), else None. With one, nothing
    in the turn is a yes, or presence, of that person (`act_as.attended_by`, `dispatch_approval.check`)."""
    ref = getattr(turn, "origin_ref", None)
    by = ref.get(WRITTEN_BY) if isinstance(ref, dict) else None
    if not isinstance(by, dict) or not by.get("name"):
        return None
    return {k: str(by[k]) for k in ("name", "agent") if by.get(k)}


def unknown(*, via: str) -> Initiator:
    return Initiator(UNKNOWN, via, "")


def for_request(request, *, via: str) -> Initiator:
    """The asker behind an HTTP request, graded by how it authenticated.

    `request.auth_method` is stamped by `BearerTokenAuthMiddleware`; a request it
    did not touch was authenticated by canopy's own session.

    A request an MCP tool call dispatched in-process (`request.via_mcp`) is
    `via=mcp:<tool>` rather than the route's own channel: "chat" would claim
    someone typed in canopy's chat, when a program called `canopy_sessions_send`.
    """
    if getattr(request, "via_mcp", False):
        via = f"mcp:{getattr(request, 'mcp_tool', '') or via}"
    contact = getattr(request, "contact", None)
    if contact is not None:
        return for_contact(contact, via=via)
    user = getattr(request, "user", None)
    # A session a token opened is that token: its owner did not sign in and is not typing (`views_debug`).
    method = getattr(request, "auth_method", "") or (PAT if is_minted(getattr(request, "session", None)) else SESSION)
    return for_user(user, via=via, assurance=method)


def for_scope(scope, *, via: str) -> Initiator:
    """The same question for a WebSocket scope (`RealtimeAuthMiddleware`)."""
    contact = scope.get("contact")
    if contact is not None:
        return for_contact(contact, via=via)
    return for_user(scope.get("user"), via=via,
                    assurance=scope.get("auth_method") or SESSION)


def channel(request, default: str) -> str:
    """The channel a request came through. An app-delegated or contact token
    means an embedding host's widget, and names the host — "chat" would hide
    that the person was on connect-labs rather than in canopy. A RELAY contact
    token (`ContactToken.channel`) is the host carrying the conversation over a
    channel of its own: `relay:<site>:<channel>`.

    Takes a WebSocket scope (a dict) too: a widget's chat socket is the same
    host's widget as its REST sends."""
    if isinstance(request, dict):
        app = request.get("delegated_app")
        relay = request.get("relay_channel") or ""
    else:
        app = getattr(request, "delegated_app", None)
        relay = getattr(request, "relay_channel", "") or ""
    if app is None:
        return default
    return f"relay:{app.name}:{relay}" if relay else f"widget:{app.name}"


def _agent_login_of(user) -> Agent | None:
    """The agent whose own login `user` is — `Agent.user`, or, for an
    agent whose login predates that link, the user holding its mailbox address.
    Once per person per request: a turn list asks it of every row's initiator."""
    return request_memo.memo(("agent_login_of", user.pk, user.email or ""),
                             lambda: _read_agent_login_of(user), tables=_AGENT_TABLES)


_AGENT_TABLES = frozenset({Agent._meta.db_table})


def _read_agent_login_of(user) -> Agent | None:
    agent = Agent.objects.filter(user_id=user.pk).only("slug", "workspace_id").first()
    if agent is None and user.email:
        agent = Agent.objects.filter(email__iexact=user.email).only("slug", "workspace_id").first()
    return agent


def _on_behalf_of(turn) -> dict | None:
    """The person an agent's turn was started for (`origin_ref.on_behalf_of`, which only
    the server stamps), as the receiving agent reads them: who, and what they are to IT."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    rec = ref.get("on_behalf_of")
    if not isinstance(rec, dict) or not rec.get("user_id"):
        return None
    from .caller_context import relationship_for_user  # noqa: PLC0415 — cycle: caller_context imports this module

    person = get_user_model().objects.filter(pk=rec["user_id"]).first()
    if person is None:
        return None
    return {
        "user": {"id": person.pk, "email": person.email,
                 "name": person.get_full_name() or person.email},
        "relationship": relationship_for_user(person, getattr(turn, "acting_agent", None)),
        "via_agent": rec.get("agent", ""),
        "turn": rec.get("turn", ""),
    }


def describe(turn) -> dict:
    """The initiator as the API and the runner see it. Names, not ids alone:
    the agent is going to read this and address a person."""
    user = getattr(turn, "initiator_user", None)
    contact = getattr(turn, "initiator_contact", None)
    out: dict = {
        "kind": turn.initiator_kind or UNKNOWN,
        "via": turn.initiator_via,
        "assurance": turn.initiator_assurance,
        # Not the words of `user` below, who the turn runs for: an agent's report, or canopy's own news.
        "written_by": written_by(turn),
    }
    if user is not None:
        out["user"] = {
            "id": user.pk,
            "email": user.email,
            "name": user.get_full_name() or user.email,
        }
        # AN AGENT'S OWN LOGIN is not a person either: a turn it started (an agent
        # driving a widget to test itself, calling canopy as itself) must never be
        # read as someone's request (an agent that saw its own widget test runs under its own
        # login could conclude the widget hides who asks). Say it outright.
        asking = _agent_login_of(user)
        if asking is not None:
            login_of = asking.slug
            out["agent_login"] = login_of
            out["agent_workspace"] = asking.workspace_id
            out["self"] = bool(turn.agent_id) and login_of == getattr(turn.agent, "slug", None)
            # WHO THE AGENT WAS WORKING FOR. Always present on an agent's turn — the
            # person, or null when it acted on its own — so the agent receiving the work
            # never has to guess whether a human is behind it (turn_asker).
            out["on_behalf_of"] = _on_behalf_of(turn)
    if contact is not None:
        out["contact"] = {
            "id": contact.pk,
            "email": getattr(contact, "email", "") or "",
            "name": getattr(contact, "display_name", "") or getattr(contact, "email", ""),
        }
    if turn.initiator_agent:
        out["agent"] = turn.initiator_agent
    if out["kind"] == SYSTEM:
        # A TRIGGER fired it (apps/harness/triggers.py) — a schedule, or alarm mail
        # from a bound sender. The agent must know no person is asking: `user` here
        # is who SET IT UP and is accountable for it, not who wrote in.
        from .triggers import describe as describe_trigger  # noqa: PLC0415 — triggers imports models

        trigger = describe_trigger(turn)
        if trigger is not None:
            out["trigger"] = trigger
    # WHICH credential and program, and what it was started from — the half an
    # assurance grade cannot say: `pat` is every script on that person's token
    # AND their CLI. See apps/harness/provenance.py.
    from .provenance import parent_of

    prov = getattr(turn, "provenance", None) or {}
    out["credential"] = prov.get("credential") or None
    out["client"] = prov.get("client", "")
    out["parent"] = parent_of(turn)
    return out
