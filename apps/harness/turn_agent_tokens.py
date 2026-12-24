"""The agent login a runner gets for ONE turn — issued while it holds the turn, dead after.

An agent's runner turn acts as the agent with a login scoped to the turn, not with the
agent's stored, never-expiring `canopy-pat` (a bearer secret that lets whoever holds it be
the agent). canopy-web knows which box claimed which turn of which agent, so it hands that
box a `PersonalToken` for `Agent.user` that expires in `TTL` and is revoked as soon as the
turn stops executing on that runner.

Who gets one is decided in `issue` (every refusal says why); `revoke_for_turn` and
`revoke_stale` end them. The route is `api_turn_agent_token.py`.

**Laptop sessions (session-scoped).** On a laptop (emdash) runner the turn finishes the
moment its Claude session exists, and the person goes on driving that session for as
long as they like. So there the login follows the SESSION: `issue_for_session` mints one
for a finished turn whose chat session is still active and bound to the same runner
under the same session key, and it is held exactly as long as that stays true. Every
action it takes is still tied to `turn` — the turn that opened the session, and so who
started the work — instead of to a stored login nobody can attribute.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding, Session
from apps.tokens.models import PersonalToken

from .models import Turn, TurnAgentToken
from .routing import EXECUTING
from .sensitivity import conversation_of

logger = logging.getLogger(__name__)

#: The longest a turn token lives. A turn that runs longer asks again.
TTL = dt.timedelta(hours=12)
#: The `AgentCredentialRead.name` an issue is logged under, beside the vault reads.
READ_NAME = "turn-agent-token"


class Refused(Exception):
    """This turn gets no agent login; the message says why."""


def turn_agent(turn: Turn):
    """The agent this turn runs AS on a runner: its own, or its chat's. Not a project
    turn's configured fallback agent — a runner runs a project turn as no agent."""
    if turn.agent_id:
        return turn.agent
    cs = getattr(turn, "chat_session", None)
    if cs is not None and cs.agent_id:
        return cs.agent
    return None


def refusal(turn: Turn) -> str:
    """Why this turn may not have an agent login, or "" when it may."""
    if turn.origin == Turn.ORIGIN_LOCAL:
        return ("a direct turn is a person's own session, which acts as that person — "
                "it is never given its agent's login")
    if turn.capability:
        from apps.agents import published_profiles# noqa: PLC0415 — interface imports harness
        return (f"this turn is confined to {published_profiles.stamp_words(turn.capability)}, and a "
                f"confined turn is never given its agent's login")
    agent = turn_agent(turn)
    if agent is None:
        return "this turn runs as no agent"
    user = agent.user
    if user is None:
        return f"{agent.slug} has no canopy login of its own (Settings → Security → Canopy login)"
    if not user.is_active:
        return f"{agent.slug}'s canopy login is deactivated"
    return ""


def issue(turn: Turn, runner) -> dict:
    """Mint a fresh agent login for `turn`, held by `runner`. Raises Refused.

    The caller has already checked that `runner` holds the turn and may hold its
    agent. Each call mints a new token; earlier ones for the turn stay valid until
    the turn ends (a runner that lost its copy just asks again)."""
    why = refusal(turn)
    if why:
        raise Refused(why)
    agent = turn_agent(turn)
    with transaction.atomic():
        raw, token = PersonalToken.create_for_user(
            user=agent.user, ttl=TTL,
            label=f"turn {str(turn.pk)[:8]} on {runner.name} (turn-scoped)"[:200])
        TurnAgentToken.objects.create(turn=turn, runner=runner, token=token)
    _audit(turn, runner, agent)
    return {"token": raw, "expires_at": token.expires_at, "agent_slug": agent.slug,
            "turn_id": str(turn.pk)}


def live_session(turn: Turn, runner):
    """The session `turn` belongs to, if it is still active, is its agent's, and is bound to
    `runner` — the laptop case, where a finished turn's work goes on. Found by the turn's own
    session (`chat_session`, or the chat a chat turn names in `origin_ref.chat_session_id`;
    a laptop chat turn records no session key), else by the binding its session key names
    (an agent turn: mail, a schedule, a dispatch). A mail turn names both: its
    `chat_session` is the mail-thread conversation canopy-web opened on ingest, which no
    runner is ever bound to, while the session the runner spawned is bound under the
    turn's session key — so an unbound named session falls through to the key. None
    otherwise."""
    agent = turn_agent(turn)
    return _bound_session(turn, runner, session__agent=agent) if agent is not None else None


def live_conversation(turn: Turn):
    """`live_session` on the runner that ran `turn`, for a repo's turn too: the session of the
    turn's agent, or of its repo when it runs as no agent. What a caller token is held by
    (`caller_tokens.resolve`)."""
    runner = turn.claimed_by
    if runner is None:
        return None
    if turn_agent(turn) is not None:
        return live_session(turn, runner)
    project = turn.project or (turn.chat_session.project if turn.chat_session_id else "")
    if not project:
        return None
    return _bound_session(turn, runner, session__agent__isnull=True, session__project=project)


def _bound_session(turn: Turn, runner, **whose):
    # emdash only: a `computer` runner runs a person's own direct sessions (they act as the
    # person), and a cloud turn ends with its process.
    if runner.kind != runner.EMDASH or turn.claimed_by_id != runner.pk:
        return None
    qs = (RunnerBinding.objects.select_related("session")
          .filter(runner=runner, session__status=Session.ACTIVE, **whose))
    named = turn.chat_session_id or str((turn.origin_ref or {}).get("chat_session_id") or "")
    b = qs.filter(session_id=named).first() if named else None
    if b is None and turn.session_key:
        b = qs.filter(session_key=turn.session_key).first()
    return b.session if b is not None else None


def issue_for_session(turn: Turn, runner, session) -> dict:
    """A login as `turn`'s agent, held while `session` stays live on `runner`."""
    why = refusal(turn)
    if why:
        raise Refused(why)
    agent = turn_agent(turn)
    try:
        with transaction.atomic():
            raw, token = PersonalToken.create_for_user(
                user=agent.user, ttl=TTL,
                label=f"session {str(session.pk)[:8]} on {runner.name} (session-scoped)"[:200])
            TurnAgentToken.objects.create(turn=turn, runner=runner, token=token, session=session)
    except ValueError as exc:
        raise Refused(f"{agent.slug}'s login cannot hold a token: {exc}") from exc
    _audit(turn, runner, agent, session=session)
    return {"token": raw, "expires_at": token.expires_at, "agent_slug": agent.slug,
            "turn_id": str(turn.pk), "session_id": str(session.pk)}


def _audit(turn: Turn, runner, agent, session=None) -> None:
    """Logged like a credential read: a row in the agent's read history, and an event.
    An audit hiccup must not deny a turn its login (the same rule as resolve)."""
    try:
        from apps.agents.services import record_credential_reads

        record_credential_reads(agent, [READ_NAME], user=runner.owner, runner=runner,
                                via="session" if session is not None else "turn", turn_id=str(turn.pk))
    except Exception:  # noqa: BLE001
        logger.exception("turn agent token: could not log the read for %s", turn.pk)
    try:
        from apps.events import services as events

        events.record(
            [{
                "source": "harness.turn_agent_tokens",
                "kind": "agent.canopy_token.issued",
                "level": "info",
                "key": f"{agent.slug}:{turn.pk}",
                "summary": (f"{agent.slug}: {'session' if session is not None else 'turn'}-scoped "
                            f"canopy login issued to {runner.name}"),
                "payload": {"agent": agent.slug, "turn": str(turn.pk), "runner": str(runner.pk),
                            "scope": "session" if session is not None else "turn",
                            "session": _conversation_id(turn, session),
                            "ttl_hours": TTL.total_seconds() / 3600},
            }],
            workspace=agent.workspace,
        )
    except Exception:  # noqa: BLE001
        logger.exception("turn agent token: could not record the event for %s", turn.pk)


def _conversation_id(turn: Turn, session=None) -> str:
    """The conversation a login was issued for, as an id: the session a
    session-scoped login follows, else the turn's own conversation — a chat turn's
    `chat_session`, an agent turn's `canopy_session` once its runner has recorded
    one, or the chat its origin names. Blank only for a turn with no conversation
    yet (a cloud agent turn asks for its login before its runner records the
    session it opens, which `session.created` then names with `parent_turn`)."""
    if session is not None:
        return str(session.pk)
    conversation = conversation_of(turn)
    if conversation is not None:
        return str(conversation.pk)
    return str((turn.origin_ref or {}).get("chat_session_id") or "") if isinstance(turn.origin_ref, dict) else ""


def _revoke(qs) -> int:
    ids = list(qs.filter(token__revoked_at__isnull=True).values_list("token_id", flat=True))
    if not ids:
        return 0
    return PersonalToken.objects.filter(pk__in=ids, revoked_at__isnull=True).update(
        revoked_at=timezone.now())


def revoke_for_turn(turn_id) -> int:
    """Revoke every TURN-scoped agent login issued for this turn (a session-scoped one
    outlives its turn by design; `revoke_stale` ends it with the session). Never raises."""
    try:
        return _revoke(TurnAgentToken.objects.filter(turn_id=turn_id, session__isnull=True))
    except Exception:  # noqa: BLE001 — the turn's own transition must still happen
        logger.exception("turn agent token: revoking %s's failed", turn_id)
        return 0


def revoke_stale() -> int:
    """Revoke every live turn login whose turn is no longer executing on the runner it
    was issued to — the catch-all for transitions made by queryset updates (requeues,
    sweeps) that never pass through `finish_turn`. Never raises."""
    try:
        held = (Q(session__isnull=True) & Q(turn__status__in=EXECUTING)
                & Q(turn__claimed_by_id=F("runner_id")))
        # A session-scoped login: held while its session is active and still bound to the
        # runner it was issued to.
        held |= (Q(session__isnull=False) & Q(session__status=Session.ACTIVE)
                 & Q(session__runner_binding__runner_id=F("runner_id")))
        live = TurnAgentToken.objects.filter(token__expires_at__gt=timezone.now())
        return _revoke(live.exclude(held))
    except Exception:  # noqa: BLE001
        logger.exception("turn agent token: stale sweep failed")
        return 0
