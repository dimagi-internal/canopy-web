"""How hard learning works in a workspace, when its owners chose it (`BrainPace`): one of `autonomy.LEVELS` by name, until
a date. Nobody chose, or the date passed: the level its fixes earn (`autonomy.level`), so a push ends by itself.

A workspace with no setting in force takes the nearest one's above it, as learning reads do (a team takes nobody's).
`MAXIMUM` is only ever chosen, never earned. While it is in force no number of runs or outputs a day stops learning
(`budget`): it reads until it has caught up, and a target's token cap is the one daily cap left. Nothing here widens what
may be read, by whom, or what a person must decide."""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.workspaces.models import MAX_DEPTH, Workspace

from .learning_reads import _parents
from .models import BrainPace

MAXIMUM = "Maximum"
#: The furthest ahead a level may be chosen for, so none outlives the reason for it.
MOST_DAYS = 31


def chosen(slug: str, now=None) -> BrainPace | None:
    """The setting in force for the workspace `slug`: its own, else the nearest one's above it; None when nobody chose."""
    live = {p.workspace_id: p for p in BrainPace.objects.filter(until__gt=now or timezone.now()).select_related("updated_by")}
    if not live or not slug:
        return None
    parents, cur, steps = _parents(), slug, 0
    while cur and steps <= MAX_DEPTH:
        if cur in live:
            return live[cur]
        cur, steps = parents.get(cur), steps + 1
    return None


def flat_out(slug: str) -> bool:
    """Whether learning in `slug` is at `MAXIMUM` now."""
    p = chosen(slug)
    return p is not None and p.level == MAXIMUM


def choose(workspace: Workspace, level: str, *, days: int, by) -> BrainPace | None:
    """Choose `level` for `workspace` for `days` from now ("": take the choice away). Returns what is in force."""
    if level:
        BrainPace.objects.update_or_create(workspace=workspace, defaults={
            "level": level, "until": timezone.now() + dt.timedelta(days=days), "updated_by": by})
    else:
        BrainPace.objects.filter(workspace=workspace).delete()
    return chosen(workspace.slug)
