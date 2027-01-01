"""Whether any PERSON has looked at a finding: agents write findings, set their status and ask about them, so nothing
else on one says that anybody ever saw it. The Learning pages say when a person opens one (`record`); an agent's read
never counts. Sent with the finding (`shown`) as a yes or no, so an agent can tell a question somebody
is weighing from one nobody has seen."""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from .models import ABOUT_A_PERSON, BrainOutput, OutputOpened

#: The first whole day opens were kept: none seen on an older finding says nothing about the days before.
KEPT_FROM = dt.datetime(2027, 1, 2, tzinfo=dt.UTC)


def record(out: BrainOutput, user) -> None:
    """`user`, a person, opened `out`: one row for each of them, with the latest time."""
    OutputOpened.objects.update_or_create(output=out, user=user, defaults={"last_at": timezone.now()})


def shown(rows) -> dict[int, dict | None]:
    """{pk: {by_a_person, since}} for `rows`, read once: yes or no, since a count or a time would say who and when where
    only two or three may read it. None for what is about a person: that they read it is theirs."""
    kept = [o for o in rows if not about_a_person(o)]
    seen = set(OutputOpened.objects.filter(output__in=[o.pk for o in kept]).values_list("output_id", flat=True)) if kept else set()
    return {o.pk: None for o in rows} | {o.pk: {"by_a_person": o.pk in seen, "since": max(o.created_at, KEPT_FROM)} for o in kept}


def about_a_person(out: BrainOutput) -> bool:
    return out.subject_user_id is not None or out.capability.purpose_class in ABOUT_A_PERSON
