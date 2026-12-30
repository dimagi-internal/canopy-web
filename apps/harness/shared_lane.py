"""Two canopy sessions whose turns resume ONE Claude session never run at once.

A box picks the Claude session of a conversation's turn by its thread key and nothing else: `origin_ref.thread_key`, else
an email's Gmail `thread_id`, with `#<profile>` for a confined caller (`canopy_runner.execute._thread_key`), looked up
under its agent (`session_sync.resolve_session`). An email turn's `chat_session` is its thread's anchor (`mail_anchor`),
and the session its mail is worked on in is another one, bound to the same key: a message sent there, or a turn canopy
starts there, resumes what the email turn resumes. `routing_orders.busy_session_ids` tells turns of one canopy session
apart and sees two; this asks by the key. The second waits, and never joins: each box delivers into a turn of its own
conversation.

Read off the turns alone, so it holds from the claim on, before the box has said which session a turn runs in.
"""
from __future__ import annotations

import hashlib

from django.db import connection

from .models import Turn

#: Namespace of the advisory lock that lets one claim for a key through at a time.
_LOCK_NS = 0x5EA7


def _key(agent_id, ref, capability: str) -> tuple | None:
    ref = ref if isinstance(ref, dict) else {}
    key = ref.get("thread_key") or ref.get("thread_id")
    if agent_id is None or not key or not isinstance(key, str):
        return None
    profile = f"#{capability}" if capability else ""
    return agent_id, key if not profile or key.endswith(profile) else key + profile


def key_of(turn: Turn) -> tuple | None:
    """What a box finds the Claude session of `turn` by, or None for a turn that is no conversation's (an agent's own
    turns run side by side, and their runner is told when a session is busy) or names no thread."""
    if turn.chat_session_id is None:
        return None
    return _key(turn.chat_session.agent_id, turn.origin_ref, turn.capability)


def running(agent_ids) -> dict:
    """{key: [(turn id, its canopy session's id)]} of the conversations of these agents that a turn runs in now."""
    from .routing_orders import EXECUTING  # noqa: PLC0415 — cycle: routing_orders asks this module

    found: dict = {}
    rows = (Turn.objects.filter(status__in=EXECUTING, chat_session__agent_id__in=list(agent_ids), rides_turn__isnull=True)
            .values_list("pk", "chat_session_id", "chat_session__agent_id", "origin_ref", "capability"))
    for pk, session_id, agent_id, ref, capability in rows:
        if (key := _key(agent_id, ref, capability)) is not None:
            found.setdefault(key, []).append((pk, session_id))
    return found


def holder_of(turn: Turn, among: dict | None = None):
    """The id of the turn that runs in `turn`'s Claude session from ANOTHER canopy session, or None. `among`: `running`,
    read once for many turns."""
    if (key := key_of(turn)) is None:
        return None
    among = running({key[0]}) if among is None else among
    return next((pk for pk, session_id in among.get(key, ()) if session_id != turn.chat_session_id and pk != turn.pk), None)


def still_free(turn: Turn) -> bool:
    """Asked again inside the claim's transaction, one claim for a key at a time: two boxes' claims that each read
    "nothing runs there" would otherwise both go ahead, as no index holds two canopy sessions apart."""
    if (key := key_of(turn)) is None:
        return True
    if connection.vendor == "postgresql":
        number = int.from_bytes(hashlib.sha256(repr(key).encode()).digest()[:4], "big", signed=True)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [_LOCK_NS, number])
    return holder_of(turn) is None
