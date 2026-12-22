"""Pulse's Products view: the products a workspace's tree owns, their areas, and each area's weeks, judged like a busy
area (`areas.judge`).

Who sees what is Pulse's rule (`service`): the products owned by the workspaces of the tree the viewer is a member of
(the adoption lens's scope), every area with its status, description and evidence, and its weekly numbers (counts
only: `products.AreaWeek`, canopy's own or the product's report). Proposals waiting for a decision are listed with
whether the viewer may decide them. An area's WORK, the series a flag judges, is the first of its requests, actions
and views it has; its people and errors ride beside it, and `top_share_pct` is the share of its use from its busiest
person: one power user, never named."""
from __future__ import annotations

from apps.brain import actor as actor_mod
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


def judged(products: list[Product], shown: list[Week]) -> dict[tuple[str, str], dict]:
    """{(product, area key): its shown weeks and flags} for every area with numbers, judged against the
    `areas.BASELINE_WEEKS` before the first shown."""
    weeks = busy_areas.with_baseline(shown)
    got = usage.series(products, _mondays(weeks))
    partial = [w.partial for w in weeks]
    skip = busy_areas.BASELINE_WEEKS
    out = {}
    for key, s in got.items():
        metric, work = _work(s, len(weeks))
        people = [x or 0 for x in _metric(s, pv.PEOPLE, len(weeks))]
        flags = busy_areas.judge(work, people, partial) if metric else []
        out[key] = {
            "unit": metric, "work": work[skip:], "people": _metric(s, pv.PEOPLE, len(weeks))[skip:],
            "errors": _metric(s, pv.ERRORS, len(weeks))[skip:],
            "top_share_pct": _metric(s, pv.TOP_SHARE_PCT, len(weeks))[skip:],
            "error_classes": s.error_classes[-1] if s.error_classes else {},
            "sources": sorted(s.sources),
            "flags": [{"week": weeks[f.index].start.date(), "kind": f.kind, "value": f.value, "baseline": f.baseline}
                      for f in flags if f.index >= skip],
        }
    return out


def view(request, slugs: list[str], shown: list[Week]) -> list[dict]:
    """The products owned by `slugs` (the viewer's member scope), each area with its numbers for `shown`."""
    products = list(Product.objects.filter(workspace_id__in=sorted(slugs)).order_by("slug"))
    if not products:
        return []
    numbers = judged(products, shown)
    actor, _why = actor_mod.resolve(request)
    out = []
    for p in products:
        areas = list(p.areas.order_by("key"))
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
                    "unmapped": unmapped["work"] if unmapped else None})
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
    for (slug, key), n in judged(products, shown).items():
        if not n["flags"] or (slug, key) not in names:
            continue
        name, ws = owners[slug]
        out.append({"kind": busy_areas.AREA, "key": f"{slug}/{key}", "label": f"{name}: {names[(slug, key)]}",
                    "href": f"/w/{ws}/pulse", "learners": None, "work": n["work"],
                    "people": [x or 0 for x in n["people"]], "failed": [x or 0 for x in n["errors"]],
                    "flags": n["flags"]})
    return out
