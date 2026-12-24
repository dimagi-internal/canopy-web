"""Does learning work for the people it is for: what they say of it, and what its own record says.

* **Useful**: one person's yes or no to "was this useful to you?" on an output they may read (`say`). Theirs alone: an
  agent has no opinion here, since the agent that runs a learner also decides most of its findings, and a learner graded
  by its operator says nothing. It changes no status; the scorecard counts it (`counts`).
* **Since it was done** (`after`): `came_back` (a later finding repeats it), `watching` (done less than `WATCH_DAYS` ago)
  or `quiet` (not seen again since). Done says a fix went out, not that the problem stopped.
* **Record** (`records`): of the predictions the same learner made as sure as this one and checked since, how many held.
  "80% sure" is worth what it has been worth; nothing is said under `LEAST` checked."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from django.utils import timezone

from . import findings, judgment, outputs
from .models import BrainOutput, OutputOpinion

WATCH_DAYS = 14
#: The fewest checked predictions a record is shown for.
LEAST = 5
CAME_BACK, WATCHING, QUIET = "came_back", "watching", "quiet"


def say(user, out: BrainOutput, useful: bool | None) -> None:
    """`user` found `out` useful, did not, or (None) takes back what they said."""
    if useful is None:
        OutputOpinion.objects.filter(output=out, user=user).delete()
    else:
        OutputOpinion.objects.update_or_create(output=out, user=user, defaults={"useful": useful})


def mine(user, rows) -> dict[int, bool]:
    """What `user` said of each of `rows`, where they said anything."""
    return dict(OutputOpinion.objects.filter(user=user, output__in=[o.pk for o in rows]).values_list("output_id", "useful"))


def counts(rows) -> dict[int, tuple[int, int]]:
    """`{output: (useful, not useful)}` over everyone who said."""
    got: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for pk, useful in OutputOpinion.objects.filter(output__in=[o.pk for o in rows]).values_list("output_id", "useful"):
        got[pk][0 if useful else 1] += 1
    return {pk: (yes, no) for pk, (yes, no) in got.items()}


def after(rows, now=None) -> dict[int, str]:
    """Per done output of `rows`: what has happened since."""
    done = [o for o in rows if o.status == findings.DONE]
    if not done:
        return {}
    now = now or timezone.now()
    back = set(BrainOutput.objects.filter(recurs_of__in=[o.pk for o in done], state=BrainOutput.ACTIVE)
               .values_list("recurs_of_id", flat=True))
    return {o.pk: CAME_BACK if o.pk in back
            else WATCHING if (o.status_at or o.created_at) > now - dt.timedelta(days=WATCH_DAYS) else QUIET for o in done}


def records(user, rows, *, as_person: bool, acting=None) -> dict[int, dict]:
    """Per output of `rows` with a stated confidence: `{held, checked}` for its learner at that confidence in the
    output's workspace, over the findings `user` may read."""
    rated = [o for o in rows if (o.judgment or {}).get("confidence") is not None]
    if not rated:
        return {}
    marked = defaultdict(list)
    for o in (outputs.visible_to(user, as_person=as_person, acting=acting)
              .filter(capability__in={o.capability_id for o in rated}, workspace__in={o.workspace_id for o in rated},
                      judgment__has_key="scored").only("capability_id", "workspace_id", "judgment")):
        marked[(o.capability_id, o.workspace_id)].append(o)
    bands = {key: judgment.bands(got) for key, got in marked.items()}
    out = {}
    for o in rated:
        sure = float(o.judgment["confidence"])
        for b in bands.get((o.capability_id, o.workspace_id), []):
            checked = b["held"] + b["missed"]
            if b["low"] <= sure and (sure < b["high"] or b["high"] >= 1) and checked >= LEAST:
                out[o.pk] = {"held": b["held"], "checked": checked}
    return out
