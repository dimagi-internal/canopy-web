"""A caller's turn tells its owner what it was asked, in `result_note`.

A confined turn (a caller who is not the agent's owner or an admin) can act on
nothing, so its procedure ends with one line, `For <Agent>'s owner: <ask>`, and
promises the caller the request "is noted in this conversation's record on
canopy-web where the owner reviews it". The record a
caller's turn leaves is its transcript, and nobody reads the transcript of a
conversation they were not in. The runner lifts the line out (the laptop from
the session's `Stop` hook, the cloud box from the finished reply) and sends it
as an `owner_ask` turn event; this appends it to `result_note`, the one-line
outcome every view of the turn already shows its owner.

The text is re-parsed here rather than trusted, so an event can only ever add
`For …'s owner:` lines (at most `find_all`'s cap), and only to a confined turn.
"""
from __future__ import annotations

from canopy_transcript.owner_ask import find_all

from .models import Turn

#: The ledger event kind a runner sends (`TurnEvent.kind` holds 20 characters).
EVENT = "owner_ask"


def record(turn: Turn, text) -> bool:
    """Append the owner lines found in `text` to a confined turn's result note.
    True if the note changed. Idempotent: the same line twice is one line."""
    if not turn.capability:
        return False
    from . import sensitivity

    if sensitivity.is_sensitive(turn):
        return False  # a sensitive turn's words never come to rest in its note
    note = turn.result_note or ""
    added = [line for line in find_all(text) if line not in note]
    if not added:
        return False
    turn.result_note = "\n".join([note.rstrip(), *added]).strip()
    Turn.objects.filter(pk=turn.pk).update(result_note=turn.result_note)
    return True
