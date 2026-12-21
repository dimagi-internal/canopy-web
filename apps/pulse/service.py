"""Who sees which Pulse numbers, over which workspaces — decided here, BEFORE anything is counted.

A lens the viewer may not see is never counted for them (not counted and then hidden), so nothing
past their tier can leak through a field someone forgets to drop.

  workspace(user, root)  a workspace page: the ORG lens over every workspace in its tree the viewer is a
                         member of; the YOU lens, the same scope, only the viewer's own facts; the
                         BUILDER lens, the tables and the busy areas (`areas.busy`) only when the
                         viewer runs the root (`logs.read`), over the tree below it where they do.
  system()               the superuser page: every organisation (a workspace with no parent) and its
                         tree, ORG and BUILDER lenses, totals only — no person, no table.
"""
from __future__ import annotations

from apps.events import analytics
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import areas, measures
from . import products as product_areas
from .counts import Counts, count
from .weeks import MAX_WEEKS, Week, recent

#: Rows of each table a workspace page shows: the heaviest first.
TABLE_ROWS = 20


def _lenses(lenses, counts: dict[str, Counts], shown: list[Week], earlier: Counts | None) -> list[dict]:
    keys = [w.key for w in shown]
    return [{"key": lens.key, "label": lens.label, "question": lens.question,
             "measures": [{"key": m.key, "label": m.label, "unit": m.unit, "better": m.better, "help": m.help,
                           "headline": m.headline, "href": m.href,
                           "values": measures.series(m, counts, keys, earlier)} for m in measures.of_lens(lens)]}
            for lens in lenses]


def _counted(slugs, weeks: list[Week], **kw) -> tuple[dict[str, Counts], Counts]:
    """Counts for `weeks` plus the week before them (for "came back"), returned apart."""
    counts = count(slugs, weeks, **kw)
    return counts, counts.pop(weeks[0].key)


def _readable(user, root: Workspace, permission: str) -> list[str]:
    """`root` and every workspace below it where `user` holds `permission`, roles read once."""
    allowed = perms.slugs_with(user, permission)
    return [ws.slug for ws, _ in wsvc.subtree(root, allowed.__contains__)]


def _weeks(n: int, now=None) -> tuple[list[Week], list[Week]]:
    """(the weeks to count, the weeks to show): `n` shown (1..`MAX_WEEKS`), and one more counted before the first."""
    n = max(1, min(int(n), MAX_WEEKS))
    counted = recent(n + 1, now=now, most=MAX_WEEKS + 1)
    return counted, counted[1:]


def last_complete(shown: list[Week]) -> Week:
    """The newest week that is over (the one the tables and a screen's headline read), else the only one there is."""
    done = [w for w in shown if not w.partial]
    return done[-1] if done else shown[-1]


def _week_out(w: Week) -> dict:
    return {"start": w.start.date(), "end": w.end.date(), "partial": w.partial}


def workspace(user, root: Workspace, *, weeks: int, now=None) -> dict:
    counted, shown = _weeks(weeks, now)
    members = _readable(user, root, perms.READ)
    org, org_before = _counted(members, counted)
    mine, mine_before = _counted(members, counted, actor_id=user.pk)
    lenses = _lenses([measures.ORG], org, shown, org_before)
    runs_it = perms.can(user, root, perms.LOGS_READ)
    admins: list[str] = []
    tables = busy = None
    if runs_it:
        admins = _readable(user, root, perms.LOGS_READ)
        built, built_before = _counted(admins, counted)
        lenses += _lenses([measures.BUILDER, measures.LEARNING], built, shown, built_before)
        week = last_complete(shown)
        t = analytics.tables(admins, since=week.start, until=week.end)
        tables = {"week": week.start.date(), "agents": t["agents"][:TABLE_ROWS], "people": t["users"][:TABLE_ROWS]}
        busy = areas.busy(admins, shown, root_slug=root.slug, viewer=user)
        merged = busy["areas"] + product_areas.busy(admins, shown)
        merged.sort(key=lambda a: (-a["flags"][-1]["week"].toordinal(), -a["flags"][-1]["value"], a["kind"], a["key"]))
        busy["areas"] = merged[:areas.MOST_AREAS]
    lenses += _lenses([measures.YOU], mine, shown, mine_before)
    return {"workspace": root.slug, "name": root.display_name or root.slug,
            "weeks": [_week_out(w) for w in shown], "lenses": lenses, "tables": tables, "areas": busy,
            "scope": {"workspaces": len(members), "admin_workspaces": len(admins)}}


def products(request, root: Workspace, *, weeks: int, now=None) -> dict:
    """The Products view of `root`'s pulse: the products owned by the tree the viewer is a member of (the adoption
    lens's scope), their areas and each area's weeks (`products.view`)."""
    _counted_weeks, shown = _weeks(weeks, now)
    members = _readable(request.user, root, perms.READ)
    return {"workspace": root.slug, "weeks": [_week_out(w) for w in shown],
            "products": product_areas.view(request, members, shown),
            "may_add": product_areas.may_add(request, root.slug),
            "rule": {"baseline_weeks": areas.BASELINE_WEEKS, "spike_ratio": areas.SPIKE_RATIO,
                     "min_change": areas.MIN_CHANGE, "min_people": areas.MIN_PEOPLE,
                     "growth_weeks": areas.GROWTH_WEEKS}}


def organisations() -> list[Workspace]:
    """Every organisation: a workspace (never a team) with no parent."""
    return list(Workspace.objects.filter(parent__isnull=True, kind=Workspace.WORKSPACE).order_by("slug"))


def system(*, weeks: int, now=None) -> dict:
    counted, shown = _weeks(weeks, now)
    orgs = []
    for root in organisations():
        slugs = [root.slug, *sorted(wsvc.descendant_slugs({root.slug}))]
        counts, before = _counted(slugs, counted)
        orgs.append({"workspace": root.slug, "name": root.display_name or root.slug, "workspaces": len(slugs),
                     "lenses": _lenses([measures.ORG, measures.BUILDER, measures.LEARNING], counts, shown, before)})
    return {"weeks": [_week_out(w) for w in shown], "organisations": orgs}
