"""A turn that repeats another, or goes on with it: who it is for, and what it is held to.

Asked again after an approval, moved off a dead machine, carried on after a cut: each writes a NEW turn for an
older one's asker. Whatever the older turn was refused, the new one is refused too, so every such place gets its
initiator and these keys from `again`, never by copying columns itself. `tests/test_a_repeated_turn_keeps_its_limits.py`
lists the places, and fails on one that is not listed.
"""
from __future__ import annotations

import dataclasses

from apps.workspaces import role_cap

from . import initiator as who
from . import turn_asker, turn_mode


#: `Turn.origin_ref` keys of a turn canopy wrote to move a conversation or carry on after a cut, whoever it runs for.
#: Such a turn may be older than the mark that says so (`initiator.BY_CANOPY`).
CANOPY_CARRIED = ("continues_turn", "transfer_from", "handoff")


def canopy_carried(turn) -> bool:
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    return any(ref.get(k) for k in CANOPY_CARRIED)


def limited(initiator: who.Initiator, turn) -> who.Initiator:
    """`initiator`, for a turn that goes on with `turn`: scoped to the one person `turn` was scoped to, if it was
    (`turn_asker.READS_FOR`). `enqueue_turn` writes it, and drops a copy in `origin_ref`."""
    scope = turn_asker.reads_for_of(turn) if turn is not None else None
    return initiator if scope is None else dataclasses.replace(initiator, reads_for=scope)


def again(turn, *, as_: who.Initiator | None = None, canopys_words: bool = False) -> tuple[who.Initiator, dict]:
    """(the initiator, `origin_ref` keys) of a turn that repeats `turn` or goes on with it. Everything carried only
    ever refuses: who wrote its words when the person did not (`initiator.WRITTEN_BY`), the review it is held to
    (`turn_mode.HELD_TO`), its lowered role (`acts_as`) and the one person it is scoped to (`limited`).

    `as_`: whoever asks for the repeat, when that is not `turn`'s own asker. `canopys_words`: canopy wrote what the
    new turn says, so unless an agent wrote `turn`'s, it is marked as canopy's."""
    asker = as_ or who.Initiator(
        turn.initiator_kind or who.UNKNOWN, turn.initiator_via, turn.initiator_assurance, user=turn.initiator_user,
        contact=turn.initiator_contact, agent_slug=turn.initiator_agent)
    writer = who.written_by(turn) or asker.written_by or (
        who.BY_CANOPY if canopys_words or canopy_carried(turn) else None)
    was = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    held = {}
    if was.get(turn_mode.HELD_TO):
        held[turn_mode.HELD_TO] = was[turn_mode.HELD_TO]
    if cap := role_cap.cap_from(was.get("acts_as")):
        held["acts_as"] = cap
    return limited(dataclasses.replace(asker, written_by=writer), turn), held
