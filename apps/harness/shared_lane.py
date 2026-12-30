"""Two canopy sessions whose turns resume ONE Claude session never run at once.

A box picks the Claude session of a conversation's turn by its thread key and nothing else: `origin_ref.thread_key`, else
an email's Gmail `thread_id`, with `#<profile>` for a confined caller (`canopy_runner.execute._thread_key`), looked up
under its agent (`session_sync.resolve_session`). An email turn's `chat_session` is its thread's anchor (`mail_anchor`),
and the session its mail is worked on in is another one, bound to the same key: a message sent there, or a turn canopy
starts there, resumes what the email turn resumes. `routing_orders.busy_session_ids` tells turns of one canopy session
apart and sees two; this asks by the key. The second waits, and never joins: each box delivers into a turn of its own
conversation. A dispatched turn that goes on with a mail thread by its key (`origin_ref.thread_key`) is in no canopy session
and resumes the same one, so it takes turns with both. Dispatched turns among themselves, and beside a chat that is no
mail, run as they always did: their runner is told that the session is busy and opens another (`resolve_session`).

Read off the turns alone, so it holds from the claim on, before the box has said which session a turn runs in.
"""
from __future__ import annotations

import hashlib

from django.db import connection
from django.db.models import Q

from apps.canopy_sessions.models import Session

from .models import Turn

#: Namespace of the advisory lock that lets one claim for a key through at a time.
_LOCK_NS = 0x5EA7


#: The name of a task a runner found open on its own machine (`session_sync.report_sessions`). Two machines may each have a
#: "site-fix"; every other key names one conversation wherever it runs.
_ON_ONE_MACHINE = "emdash:"


def _key(agent_id, ref, capability: str, runner_id) -> tuple | None:
    ref = ref if isinstance(ref, dict) else {}
    key = ref.get("thread_key") or ref.get("thread_id")
    if agent_id is None or not key or not isinstance(key, str):
        return None
    profile = f"#{capability}" if capability else ""
    machine = str(runner_id or "") if key.startswith(_ON_ONE_MACHINE) else ""
    return agent_id, key if not profile or key.endswith(profile) else key + profile, machine


def key_of(turn: Turn) -> tuple | None:
    """What a box finds the Claude session of `turn` by, or None for a turn that names no thread: it has a session of
    its own."""
    if turn.chat_session_id is None:
        return _key(turn.agent_id, turn.origin_ref, turn.capability, turn.claimed_by_id)
    binding = getattr(turn.chat_session, "runner_binding", None)
    return _key(turn.chat_session.agent_id, turn.origin_ref, turn.capability, binding and binding.runner_id)


def running(agent_ids) -> dict:
    """{key: [(turn id, its canopy session's id, None for a dispatched turn)]} of the turns of these agents that run now."""
    from .routing_orders import EXECUTING  # noqa: PLC0415 — cycle: routing_orders asks this module

    found: dict = {}
    of_these = Q(chat_session__agent_id__in=list(agent_ids)) | Q(chat_session__isnull=True, agent_id__in=list(agent_ids))
    rows = (Turn.objects.filter(of_these, status__in=EXECUTING, rides_turn__isnull=True)
            .values_list("pk", "chat_session_id", "chat_session__agent_id", "agent_id", "origin_ref", "capability",
                         "chat_session__runner_binding__runner_id", "claimed_by_id"))
    for pk, session_id, chats_agent, own_agent, ref, capability, bound_to, claimed_by in rows:
        agent_id, runner_id = (own_agent, claimed_by) if session_id is None else (chats_agent, bound_to)
        if (key := _key(agent_id, ref, capability, runner_id)) is not None:
            found.setdefault(key, []).append((pk, session_id))
    return found


def _is_mail(key: tuple) -> bool:
    """Whether `key` is an email thread's: the thread has a record under it (`session_sync.email_thread_session`)."""
    from .session_sync import EMAIL_THREAD_KEY, EMAIL_THREAD_PREFIX  # noqa: PLC0415 — cycle: session_sync asks this module

    thread = f"{EMAIL_THREAD_PREFIX}{key[1].split('#', 1)[0]}"
    return Session.objects.filter(agent_id=key[0], **{f"metadata__{EMAIL_THREAD_KEY}": thread}).exists()


def holder_of(turn: Turn, among: dict | None = None):
    """The id of the turn that runs in `turn`'s Claude session from ANOTHER canopy session, or None. `among`: `running`,
    read once for many turns."""
    if (key := key_of(turn)) is None:
        return None
    among = running({key[0]}) if among is None else among
    others = [x for x in among.get(key, ()) if x[1] != turn.chat_session_id and x[0] != turn.pk]
    if others and (turn.chat_session_id is None or None in {session_id for _pk, session_id in others}) and not _is_mail(key):
        others = [x for x in others if None not in (turn.chat_session_id, x[1])]
    return others[0][0] if others else None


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
