"""When what a finding describes happened, as opposed to when learning read about it (`BrainOutput.last_seen_at`).

A run may read a session a day after it ended, so `last_seen_at` says nothing about whether a fix came before or after
the problem. Each piece of a finding's evidence quotes one message (`grounding.check`), and that message has its own
time. In one session the first message quoted is taken: a later quote is often the same session working on the fix.
Across sessions the latest of those is taken: the last time it happened. Read, not stored, so it holds for every
finding already made and follows the evidence as repeats fold in."""
from __future__ import annotations

import datetime as dt

from apps.canopy_sessions.models import Message

from .models import BrainSource


def _quoted(out) -> set[tuple[int, int]]:
    """The (source, message index) of each piece of evidence, leaving out any that is not in that shape."""
    body = out.body if isinstance(out.body, dict) else {}
    evidence = body.get("evidence")
    return {(e["source"], e["index"]) for e in (evidence if isinstance(evidence, list) else [])
            if isinstance(e, dict) and type(e.get("source")) is int and type(e.get("index")) is int and e["index"] >= 0}


def all_before(evidence, when: dt.datetime) -> bool:
    """Whether every message `evidence` quotes was written before `when`. False when nothing is quoted or one of them
    cannot be dated: nothing then says it is old."""
    pairs = {(e["source"], e["index"]) for e in (evidence if isinstance(evidence, list) else [])}
    if not pairs:
        return False
    session_of = dict(BrainSource.objects.filter(pk__in={s for s, _ in pairs}, session__isnull=False)
                      .values_list("pk", "session_id"))
    at = {(session, index): made for session, index, made in
          Message.objects.filter(session_id__in=set(session_of.values()), turn_index__in={i for _, i in pairs})
          .order_by().values_list("session_id", "turn_index", "created_at")}
    made = [at.get((session_of.get(source), index)) for source, index in pairs]
    return all(m is not None and m < when for m in made)


def times(outs) -> dict[int, dt.datetime]:
    """For each of `outs` whose evidence still names stored messages, when it last happened. Two reads for a page."""
    quoted = {o.pk: q for o in outs if (q := _quoted(o))}
    sources = {s for q in quoted.values() for s, _ in q}
    session_of = dict(BrainSource.objects.filter(pk__in=sources, session__isnull=False)
                      .values_list("pk", "session_id"))
    at = {(session, index): when for session, index, when in
          Message.objects.filter(session_id__in=set(session_of.values()),
                                 turn_index__in={i for q in quoted.values() for _, i in q})
          .order_by().values_list("session_id", "turn_index", "created_at")}
    found: dict[int, dt.datetime] = {}
    for pk, pairs in quoted.items():
        first: dict = {}
        for source, index in pairs:
            session = session_of.get(source)
            when = at.get((session, index))
            if when is not None and (session not in first or when < first[session]):
                first[session] = when
        if first:
            found[pk] = max(first.values())
    return found
