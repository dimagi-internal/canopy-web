"""Pulse's Products view: the products a workspace's tree owns, their areas, and each area's weeks, judged like a busy
area (`areas.judge`).

Who sees what is Pulse's rule (`service`): the products owned by the workspaces of the tree the viewer is a member of
(the adoption lens's scope), every area with its status, description and evidence, and its weekly numbers (counts
only: `products.AreaWeek`, canopy's own or the product's report). Proposals waiting for a decision are listed with
whether the viewer may decide them. An area's WORK, the series a flag judges, is the first of its requests, actions
and views it has, with how much people used it themselves and how much agents did where the product tells them apart
(`_side`); its people and errors ride beside it, and `top_share_pct` is the share of its use from its busiest person: one power
user, never named. Its errors are the product's own problems (`products.problem_counts`), not the failed requests its
usage report counts, and None for a week canopy did not hear all of.

A flag says use changed, so it needs weeks that can be compared (`_comparable`): it and its baseline all counted, whole
but for the week still running, and counted the same way. A week nobody reported is not a week of no use."""
from __future__ import annotations

from django.db.models import Prefetch

from apps.brain import actor as actor_mod
from apps.products import problem_counts
from apps.products import services as psvc
from apps.products import usage
from apps.products import vocabulary as pv
from apps.products.models import Product, ProductArea

from . import areas as busy_areas
from .weeks import Week

#: The series an area's flags judge: the first of these it reports.
WORK = (pv.REQUESTS, pv.ACTIONS, pv.VIEWS)


def _mondays(weeks: list[Week]):
    return [w.start.date() for w in weeks]


def _work(s: usage.AreaSeries | None, n: int) -> tuple[str, list[int]]:
    for metric in WORK:
        if s is not None and metric in s.values:
            return metric, [x or 0 for x in s.values[metric]]
    return "", [0] * n


def _metric(s: usage.AreaSeries | None, metric: str, n: int) -> list[int | None]:
    return list(s.values[metric]) if s is not None and metric in s.values else [None] * n


def _side(s: usage.AreaSeries | None, actor: str, n: int) -> list[int | None]:
    """How much `actor`'s side used the area each week: the largest of its `WORK` counts. They overlap (an action is
    often a request too), so they are not added; and one alone may leave a side out (canopy's requests are all agents',
    its page views all people's)."""
    held = [vals for metric, vals in s.by_actor.get(actor, {}).items() if metric in WORK] if s is not None else []
    return [max((x for x in week if x is not None), default=None) for week in zip(*held, strict=True)] or [None] * n


def _comparable(states: list[str], how: list[int], i: int) -> bool:
    """May week `i` be judged against the `BASELINE_WEEKS` before it: were they all counted whole (`i` itself may
    still be running), by one definition (`how`, its version each week)?"""
    before = range(i - busy_areas.BASELINE_WEEKS, i)
    return states[i] != usage.NONE and all(states[j] == usage.COMPLETE and how[j] == how[i] for j in before)


def judged(products: list[Product], shown: list[Week], *, now=None) -> tuple[dict, dict]:
    """({(product, area key): its shown weeks and flags} for every area with numbers, judged against the
    `areas.BASELINE_WEEKS` before the first shown; {product: how each shown week was counted and what its metrics
    mean})."""
    weeks = busy_areas.with_baseline(shown)
    mondays = _mondays(weeks)
    got = usage.series(products, mondays)
    held = usage.reports({p.slug for p in products}, mondays)
    counted = {(slug, m) for (slug, _), s in got.items() for vals in s.values.values()
               for m, x in zip(mondays, vals, strict=True) if x is not None}
    skip = busy_areas.BASELINE_WEEKS
    how = {}
    for p in products:
        rows = [usage.report_out(m, held.get((p.slug, m)), counted=(p.slug, m) in counted, now=now) for m in mondays]
        newest = next((held[(p.slug, m)] for m in reversed(mondays) if (p.slug, m) in held), None)
        how[p.slug] = {"all": rows, "reports": rows[skip:],
                       "metrics": [{**m, "means": problem_counts.MEANS, "version": 0} if m["metric"] == pv.ERRORS else m
                                   for m in usage.metrics_out(newest)]}
    failures = problem_counts.weeks({p.slug for p in products}, mondays[skip:], now=now)
    out = {}
    for key, s in got.items():
        rows = how[key[0]]["all"]
        errors = [week.get(key[1], {}) if (week := failures.get((key[0], m))) is not None else None
                  for m in mondays[skip:]]
        states = [r["state"] for r in rows]
        partial = [w.partial or state != usage.COMPLETE for w, state in zip(weeks, states, strict=True)]
        metric, work = _work(s, len(weeks))
        versions = [r.get("versions", {}).get(metric, 0) for r in rows]
        people = [x or 0 for x in _metric(s, pv.PEOPLE, len(weeks))]
        flags = [f for f in (busy_areas.judge(work, people, partial) if metric else [])
                 if _comparable(states, versions, f.index)]
        out[key] = {
            "unit": metric, "work": work[skip:],
            "by_people": _side(s, pv.PERSON, len(weeks))[skip:],
            "by_agents": _side(s, pv.AGENT, len(weeks))[skip:], "people": _metric(s, pv.PEOPLE, len(weeks))[skip:],
            "errors": [None if e is None else sum(e.values()) for e in errors],
            "top_share_pct": _metric(s, pv.TOP_SHARE_PCT, len(weeks))[skip:],
            "error_classes": dict(errors[-1] or {}) if errors else {},
            "sources": sorted(s.sources),
            "flags": [{"week": weeks[f.index].start.date(), "kind": f.kind, "value": f.value, "baseline": f.baseline}
                      for f in flags if f.index >= skip],
        }
    return out, how


def view(request, slugs: list[str], shown: list[Week]) -> list[dict]:
    """The products owned by `slugs` (the viewer's member scope), each area with its numbers for `shown`."""
    products = list(Product.objects.filter(workspace_id__in=sorted(slugs)).order_by("slug").prefetch_related(
        Prefetch("areas", ProductArea.objects.order_by("key"))))
    if not products:
        return []
    numbers, how = judged(products, shown)
    actor, _why = actor_mod.resolve(request)
    out = []
    for p in products:
        areas = list(p.areas.all())
        live = [a for a in areas if a.status != ProductArea.RETIRED]
        rows = []
        for a in live:
            n = numbers.get((p.slug, a.key))
            rows.append({"key": a.key, "name": a.name, "description": a.description, "status": a.status,
                         "provenance": a.provenance, "evidence": list(a.evidence or []),
                         "proposal": psvc.has_proposal(a), "pending": a.pending or None,
                         "entity": f"area:{p.slug}/{a.key}", "usage": n})
        unmapped = numbers.get((p.slug, pv.UNMAPPED))
        out.append({"slug": p.slug, "name": p.name, "workspace": p.workspace_id, "repos": list(p.repos or []),
                    "description": p.description,
                    "may_manage": actor is not None and actor.may_manage(p.workspace_id),
                    "proposals": sum(r["proposal"] for r in rows), "areas": rows,
                    "unmapped": unmapped["work"] if unmapped else None,
                    "reports": how[p.slug]["reports"], "metrics": how[p.slug]["metrics"]})
    return out


def may_add(request, slug: str) -> bool:
    """May the viewer add a product to `slug` (`products.api.create_product`'s rule)?"""
    actor, _why = actor_mod.resolve(request)
    return actor is not None and actor.may_manage(slug)


def busy(slugs: list[str], shown: list[Week]) -> list[dict]:
    """Product areas flagged in a shown week, as busy areas of kind `area` (`areas.busy`'s shape)."""
    products = list(Product.objects.filter(workspace_id__in=sorted(slugs)))
    if not products:
        return []
    names = {(a.product.slug, a.key): a.name for a in ProductArea.objects.filter(product__in=products)
             .exclude(status=ProductArea.RETIRED).select_related("product")}
    owners = {p.slug: (p.name, p.workspace_id) for p in products}
    out = []
    for (slug, key), n in judged(products, shown)[0].items():
        if not n["flags"] or (slug, key) not in names:
            continue
        name, ws = owners[slug]
        out.append({"kind": busy_areas.AREA, "key": f"{slug}/{key}", "label": f"{name}: {names[(slug, key)]}",
                    "href": f"/w/{ws}/pulse?view=products", "learners": None, "work": n["work"],
                    "people": [x or 0 for x in n["people"]], "failed": [x or 0 for x in n["errors"]],
                    "flags": n["flags"]})
    return out
