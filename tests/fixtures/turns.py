"""Turns somebody asked for, and the login a turn runs with."""
from __future__ import annotations

import uuid

from apps.harness import turn_agent_tokens
from apps.harness.models import Turn


def asked_turn(by, **fields) -> Turn:
    """A turn `by` started from canopy-web's chat, in their own signed-in session. Name what it
    runs on (`agent=` or `chat_session=`), its `status` and `claimed_by`."""
    return Turn.objects.create(**{
        "origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "idempotency_key": uuid.uuid4().hex, "initiator_kind": "user",
        "initiator_via": "chat", "initiator_assurance": "session", "initiator_user": by, **fields})


def coach_turn(w, *, kind="user", by=None, assurance="session", status=Turn.RUNNING, **fields) -> Turn:
    """trellis, coaching on the world's box."""
    return asked_turn(by, agent=w["trellis"], prompt="coach", status=status, claimed_by=w["box"],
                      initiator_kind=kind, initiator_assurance=assurance, **fields)


def box_login(w, turn) -> str:
    """The agent login canopy issues the world's box for `turn`."""
    return turn_agent_tokens.issue(turn, w["box"])["token"]


def agent_login(agent, box, *, by):
    """A Client with the agent's own login, in a running turn on `box` that `by` asked for."""
    from apps.harness import turn_agent_tokens  # noqa: PLC0415 — only this one needs it
    from tests.token_helpers import bearer_client  # noqa: PLC0415 — as above

    turn = asked_turn(by, prompt="x", status=Turn.RUNNING, claimed_by=box, initiator_assurance="session", agent=agent)
    return bearer_client(turn_agent_tokens.issue(turn, box)["token"])
