"""Whether any PERSON has looked at a finding: agents write findings, set their status and ask about them, so nothing
else on one says that anybody ever saw it. The Learning pages say when a person opens one (`record`); an agent's read
never counts. Sent with the finding (`shown`) as a count and a time, never who, so an agent can tell a question somebody
is weighing from one nobody has seen."""
from __future__ import annotations

import datetime as dt

from django.db.models import Count, Max
from django.utils import timezone

from .models import ABOUT_A_PERSON, BrainOutput, OutputOpened

#: The first whole day opens were kept: none seen on an older finding says nothing about the days before.
KEPT_FROM = dt.datetime(2027, 1, 2, tzinfo=dt.UTC)


def record(out: BrainOutput, user) -> None:
    """`user`, a person, opened `out`: one row for each of them, with the latest time."""
    OutputOpened.objects.update_or_create(output=out, user=user, defaults={"last_at": timezone.now()})


def shown(rows) -> dict[int, dict | None]:
    """{pk: {people, last_at, since}} for `rows`, read once. None for what is about a person: that they read it is
    theirs, and their coach reads the same row."""
    kept = [o for o in rows if o.subject_user_id is None and o.capability.purpose_class not in ABOUT_A_PERSON]
    seen = {r["output_id"]: r for r in (OutputOpened.objects.filter(output__in=[o.pk for o in kept]).values("output_id")
                                        .annotate(people=Count("pk"), last_at=Max("last_at")))} if kept else {}
    got: dict[int, dict | None] = {o.pk: None for o in rows}
    for o in kept:
        row = seen.get(o.pk, {})
        got[o.pk] = {"people": row.get("people", 0), "last_at": row.get("last_at"), "since": max(o.created_at, KEPT_FROM)}
    return got
