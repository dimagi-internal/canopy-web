"""Does learning work for the people it is for: what its own record says. Nobody is asked: what people do with a
finding, and the reason they give (`findings.set_status`, `why`), say it.

* **Since it was done** (`after`): `came_back` (a later finding repeats it), `watching` (done less than `WATCH_DAYS` ago)
  or `quiet` (not seen again since). Done says a fix went out, not that the problem stopped.
* **Record** (`records`): of the predictions the same learner made as sure as this one and checked since, how many held.
  "80% sure" is worth what it has been worth; nothing is said under `LEAST` checked."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from django.utils import timezone

from . import findings, judgment, outputs
from .models import BrainOutput

WATCH_DAYS = 14
#: The fewest checked predictions a record is shown for.
LEAST = 5
CAME_BACK, WATCHING, QUIET = "came_back", "watching", "quiet"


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
