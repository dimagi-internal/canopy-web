"""Whether what a run cites is the problem happening, or a session talking about the finding already made of it.

Going through findings puts their words in a new session: it opens finding 12, says "the deploy failed", and a learner
reading it sees the same problem in one more place. Counted, that makes a one-off read as a pattern. So a quote is ABOUT
a finding (`about`) when the session was opened about it (`fixes.start`), when it comes after the session first opened it
(`_opened_at`: a canopy tool that names it, or a list that showed it), or when its own line names it by number.
What the session went through before it opened the finding is still a sighting. Stored rows only.

Words to read (`needs.READING`: a project's update, a contributor's page) claim no problem, so nothing can be mistaken for
it happening again: a session that opened or named one may still bring it up to date.

One counted before anyone noticed is taken out by the people the finding is for (`uncount`, the `uncount_output` tool);
what it held by then is about the finding from then on (`taken_out`)."""
from __future__ import annotations

import re

from django.db.models import Max

from apps.canopy_sessions.models import Message

from . import findings, needs
from .models import BrainOutput

#: canopy-web's tools about one finding (`output_id`, or `duplicate` of a merge), and those that show many.
ONE = ("get_output", "set_output_status", "add_output_fix_refs", "get_output_fix_plan", "ask_output_fix",
       "merge_outputs", "restate_output", "uncount_output")
MANY = ("list_outputs", "review_queue")
#: Where a finding's body keeps the sessions taken out of its count (`uncount`): [{source, why, at, through}].
UNCOUNTED = "uncounted"


def about(out: BrainOutput, sources, evidence) -> list[int]:
    """Of `sources` (the `BrainSource`s an emit cites), the ids of those whose part in it is about `out`: every quote
    from the source is, or nothing is quoted from it and the session opened the finding. One taken out of its count is,
    but for words said since; for words to read, only that."""
    ids, taken = _ids(out), taken_out(out)
    quoted: dict[int, list[int]] = {}
    for e in evidence if isinstance(evidence, list) else []:
        quoted.setdefault(e["source"], []).append(e["index"])
    found = []
    for s in sources:
        if s.session is None:
            continue
        rows = quoted.get(s.pk, [])
        if s.pk in taken and all(i <= taken[s.pk] for i in rows):
            found.append(s.pk)
            continue
        if out.kind in needs.READING:
            continue
        at = _opened_at(s.session, ids)
        if rows:
            named = _naming(s.session, ids, rows)
            if all((at is not None and i >= at) or i in named for i in rows):
                found.append(s.pk)
        elif at is not None:
            found.append(s.pk)
    return sorted(found)


def notes(body) -> list[dict]:
    """The notes of sessions taken out of a finding's count that its `body` keeps."""
    rows = body.get(UNCOUNTED) if isinstance(body, dict) else None
    return [n for n in (rows if isinstance(rows, list) else []) if isinstance(n, dict) and type(n.get("source")) is int]


def taken_out(out: BrainOutput) -> dict[int, int]:
    """{source taken out of `out`'s count: the last row its session had then}."""
    return {n["source"]: n.get("through") or 0 for n in notes(out.body)}


def last_row(session) -> int:
    """The last row `session` has now; 0 for none."""
    return session.messages.aggregate(last=Max("turn_index"))["last"] or 0


def _ids(out: BrainOutput) -> set[int]:
    """`out` and every finding merged into it."""
    merged = (out.body or {}).get("merged_from") if isinstance(out.body, dict) else None
    return {out.pk} | {m["id"] for m in (merged if isinstance(merged, list) else [])
                       if isinstance(m, dict) and type(m.get("id")) is int}


def _opened_at(session, ids: set[int]) -> int | None:
    """The row at which `session` first had one of `ids` in front of it; 0 for one opened about it, None if never."""
    if (session.metadata or {}).get(findings.ASKED_ABOUT) in {str(i) for i in ids}:
        return 0
    lists: set[str] = set()
    calls = (session.messages.filter(role=Message.TOOL_USE, content__name__regex=rf"(^|__)({'|'.join(ONE + MANY)})$")
             .order_by("turn_index").values_list("turn_index", "content"))
    first = None
    for index, content in calls:
        name, given = str(content.get("name")).rsplit("__", 1)[-1], content.get("input") or {}
        if name in MANY:
            lists.add(str(content.get("id") or ""))
        elif first is None and {str(given.get("output_id")), str(given.get("duplicate"))} & {str(i) for i in ids}:
            first = index
    shown = _any_id(ids, r'\\?"id\\?":\s*')
    for index, text in (session.messages.filter(role=Message.TOOL_RESULT, content__tool_use_id__in=lists)
                        .order_by("turn_index").values_list("turn_index", "plaintext") if lists else ()):
        if first is not None and index >= first:
            break
        if shown.search(text):
            return index
    return first


def _naming(session, ids: set[int], rows: list[int]) -> set[int]:
    """Of the rows `rows`, those that name one of `ids` as a finding: "finding 12", "Findings 9, 12 and 40"."""
    says = _any_id(ids, r"\b(?:finding|output)s?\b[\s#\d,&]*(?:(?:and|or)\s+)?#?(?<!\d)", re.IGNORECASE)
    return {i for i, text in session.messages.filter(turn_index__in=rows).values_list("turn_index", "plaintext")
            if says.search(text or "")}


def _any_id(ids: set[int], before: str, flags: int = 0) -> re.Pattern:
    return re.compile(before + rf"(?:{'|'.join(str(i) for i in sorted(ids))})(?!\d)", flags)
