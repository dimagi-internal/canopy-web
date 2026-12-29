"""What a session's canopy tools act as, said: an agent working for someone who does not run it reaches canopy through
their caller token (`caller_tokens.is_caller_scoped`), so its tools answer as that person and change nothing, while the
agent's own login (the `canopy` CLI) stays its own. The access rule is `caller_tokens`' and `mcp.turn_scope`'s; this
only puts it in words, for the caller envelope (`authority.canopy_tools`) and `GET /api/me/` (`acting_for`).
"""
from __future__ import annotations

from apps.tokens import kinds

from . import caller_tokens
from .models import Turn

HOW_TO_WRITE = ("Your canopy tools read as {person} and cannot change anything, so tools that write are not listed. "
                "To change something in canopy, act as yourself, {agent}: the `canopy` CLI, or the same canopy-web "
                "REST route with your own login; what {agent} may do decides. To act as {person} instead, ask them "
                "for an act-as-you permission (`canopy act-as`).")


def _said(agent, person) -> dict:
    name = person.email or "the person who asked"
    return {"agent": agent.slug, "read_as": name, "may_write": False,
            "to_write": HOW_TO_WRITE.format(person=name, agent=agent.slug)}


def of_turn(turn) -> dict | None:
    """For an agent's turn whose canopy tools read as its asker; None when they act as the agent itself, when the
    turn is confined (its `profile` says what it may use) and when no canopy user asked."""
    agent, person = turn.acting_agent, turn.initiator_user
    if agent is None or person is None or not caller_tokens.is_caller_scoped(turn):
        return None
    return _said(agent, person)


def of_request(request) -> dict | None:
    """The same for the request itself, when it was made with such a turn's token."""
    if kinds.of_request(request) is not kinds.KINDS[kinds.CALLER_TOKEN]:
        return None
    turn_id = (getattr(request, "auth_credential", None) or {}).get("turn_id")
    turn = (Turn.objects.filter(pk=turn_id).select_related("agent", "chat_session__agent", "initiator_user").first()
            if turn_id else None)
    if turn is None or turn.initiator_user_id != request.user.pk:
        return None
    return of_turn(turn)
