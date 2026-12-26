"""Does learning work for the people it is for: what its own record says. Nobody is asked: what people do with a
finding, and the reason they give (`findings.set_status`, `why`), say it.

* **Since it was done** (`after`): `came_back`, `watching` (done less than `WATCH_DAYS` ago) or `quiet` (that long
  without coming back). Done says a fix went out; only `quiet` says the problem stopped. It came back when a later finding
  repeats it from a session that began after the fix was in place, or a later check of its prediction found it had not
  held (`missed_since`). A repeat that only cites sessions from before the fix is its last sighting, not its return.
* **Record** (`records`): of the predictions the same learner made as sure as this one and checked since, how many held.
  "80% sure" is worth what it has been worth; nothing is said under `LEAST` checked."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from django.utils import timezone

from . import findings, judgment, outputs
from .knowledge.consolidate import GRACE, sessions_began
from .models import BrainOutput

WATCH_DAYS = 14
#: The fewest checked predictions a record is shown for.
LEAST = 5
CAME_BACK, WATCHING, QUIET = "came_back", "watching", "quiet"


def missed_since(out: BrainOutput, since: dt.datetime) -> bool:
    """Whether a check of `out`'s prediction made after a fix of `since` was in place found it had not held."""
    return any(not s.get("held") and dt.datetime.fromisoformat(s["at"]) > since + GRACE
               for s in (out.judgment or {}).get("scored") or [] if isinstance(s, dict) and s.get("at"))


def returned(done) -> set[int]:
    """Which of `done` (done outputs) came back after they were done (the module docstring)."""
    fixed = {o.pk: o.status_at or o.created_at for o in done}
    again = list(BrainOutput.objects.filter(recurs_of__in=fixed, state=BrainOutput.ACTIVE)
                 .values_list("pk", "recurs_of_id"))
    began = sessions_began([pk for pk, _ in again]) if again else {}
    # one whose sessions are gone cannot be dated: it counts, since nothing says the problem stopped
    return ({root for pk, root in again if pk not in began or began[pk] > fixed[root] + GRACE}
            | {o.pk for o in done if missed_since(o, fixed[o.pk])})


def after(rows, now=None) -> dict[int, str]:
    """Per done output of `rows`: what has happened since."""
    done = [o for o in rows if o.status == findings.DONE]
    if not done:
        return {}
    now, back = now or timezone.now(), returned(done)
    return {o.pk: CAME_BACK if o.pk in back
            else WATCHING if (o.status_at or o.created_at) > now - dt.timedelta(days=WATCH_DAYS) else QUIET for o in done}


def tried(rows) -> dict[int, list[dict]]:
    """Per open or accepted output of `rows` fixed before: what those fixes were, its own (it was reopened) and those of
    the findings it repeats, so the next fix is a different one."""
    live = [o for o in rows if o.status in findings.FOLDS_INTO]
    refs = {o.pk: list(o.fix_refs or []) for o in live}
    up = {o.pk: o.recurs_of_id for o in live if o.recurs_of_id}
    for _ in range(5):                                     # a problem that came back more often than this has said enough
        if not up:
            break
        roots = {o.pk: o for o in BrainOutput.objects.filter(pk__in=set(up.values()), state=BrainOutput.ACTIVE)
                 .only("pk", "fix_refs", "recurs_of_id")}
        for pk, root in list(up.items()):
            found = roots.get(root)
            refs[pk] += [r for r in (found.fix_refs or []) if r not in refs[pk]] if found else []
            if found and found.recurs_of_id:
                up[pk] = found.recurs_of_id
            else:
                del up[pk]
    return {pk: kept for pk, got in refs.items() if (kept := [r for r in got if isinstance(r, dict)])}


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
