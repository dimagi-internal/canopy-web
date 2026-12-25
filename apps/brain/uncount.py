"""Take back a sighting: a session counted as a finding's problem happening, when it was not (it only reviewed it).

`reviewing` stops such a session being counted; this corrects one counted already. The session stops being cited, and
its quotes leave the finding's evidence, so its reach (`findings.breadth`), when it last happened (`happened`) and its
rank no longer rest on it. Its lineage row STAYS: a run read it, so a removal of the session still reaches the finding.
A note of it is kept on the finding's body (`reviewing.UNCOUNTED`: which source, why, when, and how far the session went
then), which a repeat keeps and a withdrawal empties, and by which a later run cannot count the same words again.

Which sightings go. A sighting keeps its run, not what the run cited; but a run cites only what it had read by then
(`BrainRunRead`), and all it cites is cited lineage. So when this session is the only cited source a run had read, its
sighting rested on nothing else and goes. When the run had read another one, or its run is not known, the sighting
stays, and the answer names it with why (`QUOTES_ANOTHER` is certain, the others are not)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from apps.common import redact

from . import findings, reviewing
from .knowledge import project as knowledge
from .models import AGGREGATE, BrainOutput, BrainRun, BrainRunRead, OutputLineage

#: Why a sighting stays: its run also quoted another session; it had read another cited one, so it may rest on that; or
#: which run it was is not known (merged before runs were kept, or the run is gone).
QUOTES_ANOTHER, MAY_REST_ON_ANOTHER, RUN_UNKNOWN = "quotes_another", "may_rest_on_another", "run_unknown"
MAX_WHY = 500


class UncountRefusedError(ValueError):
    """This session cannot be taken out of this finding's count (a 422 at the route), with why."""


@dataclass
class Uncounted:
    output: BrainOutput
    changed: bool = False
    dropped: int = 0
    left: list[dict] = field(default_factory=list)


def uncount(out: BrainOutput, session_id, *, why: str, by, acting: dict | None = None) -> Uncounted:
    """Take the session out of what `out` counts. The caller has checked `by` may (`findings.actor_may_set`)."""
    why = redact.redact_text(" ".join((why or "").split()))[0][:MAX_WHY]
    if not why:
        raise UncountRefusedError("say why this session was not the problem happening")
    if out.capability.purpose_class == AGGREGATE:
        raise UncountRefusedError("an aggregate pattern does not say which sessions it came from")
    with transaction.atomic():
        try:
            row = findings._locked(out)
        except ValueError as e:
            raise UncountRefusedError(str(e)) from e
        if row.status == findings.DUPLICATE:
            raise UncountRefusedError(f"output {row.pk} was merged into {row.merged_into_id}: take it out of that one")
        lineage = OutputLineage.objects.filter(output_kind="brain.output", output_id=str(row.pk))
        cited = set(lineage.filter(cited=True).values_list("source_id", flat=True))
        mine = lineage.filter(source__session_id=session_id).select_related("source__session").first()
        taken = reviewing.taken_out(row)
        if mine is None or (mine.source_id not in cited and mine.source_id not in taken):
            raise UncountRefusedError(f"output {row.pk} does not count that session")
        source = mine.source_id
        if source not in cited:
            return Uncounted(row)
        if cited == {source}:
            raise UncountRefusedError(f"that session is all output {row.pk} rests on: if it is not the problem "
                                      "happening, dismiss the finding and say why")
        kept, dropped, left = _sort(row, source, cited)
        was = row.seen
        if dropped:
            gone = max(_when(s) for s in dropped)
            row.seen = max(1, row.seen - len(dropped))
            if kept and row.last_seen_at and row.last_seen_at <= gone:
                row.last_seen_at = max(_when(s) for s in kept)
            row.sightings = kept
        body = dict(row.body or {})
        for k in ("evidence", "examples"):
            if isinstance(body.get(k), list):
                body[k] = [e for e in body[k] if not (isinstance(e, dict) and e.get("source") == source)]
        note = {"source": source, "why": why, "at": timezone.now().isoformat(),
                "through": reviewing.last_row(mine.source.session)}
        body[reviewing.UNCOUNTED] = [*(n for n in reviewing.notes(row.body) if n["source"] != source), note]
        row.body = body
        row.save(update_fields=["seen", "last_seen_at", "sightings", "body", "updated_at"])
        lineage.filter(pk=mine.pk).update(cited=False)
    findings._record(row, row.status, by, {**(acting or {}), "source": source, "seen_from": was, "seen_to": row.seen,
                                           "left": len(left)},
                     kind="output.uncounted",
                     summary=f"{row.capability.slug} output {row.pk}: a session taken out of its count")
    knowledge.after_commit(output_ids=[row.pk])
    return Uncounted(row, True, len(dropped), left)


def _sort(row: BrainOutput, source: int, cited: set[int]) -> tuple[list, list, list]:
    """`row`'s sightings as (those that stay, those that go, why each one that may involve `source` stays)."""
    sightings = [s for s in (row.sightings or []) if isinstance(s, dict) and s.get("at")]
    runs = set(BrainRun.objects.filter(pk__in={s.get("run") for s in sightings} - {None}).values_list("pk", flat=True))
    read: dict[int, dict[int, dt.datetime]] = {}
    for run, src, at in BrainRunRead.objects.filter(run__in=runs, source_id__in=cited).values_list(
            "run_id", "source_id", "read_at"):
        read.setdefault(run, {})[src] = at
    # The first time this learner read the session: no sighting before that can rest on it.
    first = (BrainRunRead.objects.filter(source_id=source, run__capability_id=row.capability_id).order_by("read_at")
             .values_list("read_at", flat=True).first())
    kept, dropped, left = [], [], []
    for s in sightings:
        run, at = s.get("run"), _when(s)
        if run not in runs:
            kept.append(s)
            if first is None or at >= first:
                left.append({"at": s["at"], "why": RUN_UNKNOWN})
            continue
        had = {src for src, when in read.get(run, {}).items() if when <= at}
        if had == {source}:
            dropped.append(s)
            continue
        kept.append(s)
        if source in had:
            quoted = s is sightings[-1] and _quoted(row) & (had - {source})
            left.append({"at": s["at"], "why": QUOTES_ANOTHER if quoted else MAY_REST_ON_ANOTHER})
    return kept, dropped, left


def _quoted(row: BrainOutput) -> set[int]:
    """The sources the finding's latest sighting quotes: its evidence, which each repeat replaces. Nothing for one that
    took in another finding, whose quotes were added to it."""
    body = row.body if isinstance(row.body, dict) else {}
    evidence = body.get("evidence")
    if body.get("merged_from") or not isinstance(evidence, list):
        return set()
    return {e["source"] for e in evidence if isinstance(e, dict) and type(e.get("source")) is int}


def _when(sighting: dict) -> dt.datetime:
    return dt.datetime.fromisoformat(str(sighting["at"]))
