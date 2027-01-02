"""Products and their areas: list them, shape them, import a product's manifest, take a
product's weekly area numbers, and record the browser's page views canopy's own areas count. `docs/architecture/products.md`.

Who may:
  read     any member of the product's workspace (an owner or admin above it inherits that); unpinned lists stay in
           the caller's one organisation (`wsvc.request_workspace_slugs`).
  change   `brain.actor`: a person as themselves, or an admin agent in its own turn a person answers for, where both may
           manage learning (`brain.manage`) in the product's workspace. Never a learning run's own turn, a caller token
           or an OAuth client.
  report   a product's weekly numbers are posted by the same actors (Ada's weekly pull runs as an admin agent).
  views    only the person's own browser session; never a token, never over MCP."""
from __future__ import annotations

from typing import Literal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Count, Max, Prefetch
from django.http import HttpRequest
from django.utils import timezone
from ninja import Query, Router, Status

from apps.api.auth import session_auth
from apps.api.errors import (TYPE_CONFLICT, TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError,
                             refusals)
from apps.api.route_gates import gate
from apps.brain import actor as actor_mod
from apps.events import activity
from apps.tokens import kinds
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from . import manifest as mf
from . import page_routes, problem_work, problems, release_commits, services, usage
from .models import AreaChange, AreaWeek, ErrorFeed, Product, ProductArea, ProductKey, ProductProblem
from .schemas import (AreaChangeOut, AreaUsageIn, AreaUsageStoredOut,
                      ManifestImportIn, ManifestImportOut, PageViewsIn, PageViewsOut, ProductAreaIn, ProductAreaOut,
                      ProductAreaPatchIn, ProductConnectionOut, ProductIn, ProductKeyIn, ProductKeyMintedOut,
                      ProductKeyOut, ProductOut, ProductPatchIn, ProductProblemOut, ProductProblemsOut, ProblemDecideIn,
                      ProductUsageOut)

router = Router(auth=session_auth, tags=["products"])

def _product(request: HttpRequest, slug: str) -> Product:
    """The product, if the caller may see it (a member of its workspace); 404 otherwise, saying nothing more."""
    p = Product.objects.select_related("workspace").filter(slug=slug).first()
    if p is None or not perms.can(request.user, p.workspace_id, perms.READ):
        raise ProblemError(404, "No such product", type_=TYPE_NOT_FOUND)
    return p


def _manager(request: HttpRequest, product: Product):
    """The actor changing `product`'s areas (`brain.actor`), else a 403."""
    actor = actor_mod.of(request)
    if not actor.may_manage(product.workspace_id):
        raise ProblemError(403, "Only an owner or admin of the product's workspace may change its areas",
                           type_=TYPE_FORBIDDEN)
    actor_mod.note(request, actor)
    return actor


def _may_manage(request: HttpRequest, product: Product) -> bool:
    actor, _why = actor_mod.resolve(request)
    return actor is not None and actor.may_manage(product.workspace_id)


def _area(product: Product, key: str) -> ProductArea:
    a = ProductArea.objects.filter(product=product, key=key).first()
    if a is None:
        raise ProblemError(404, "No such area", type_=TYPE_NOT_FOUND)
    return a


def _names(user_ids) -> dict[int, str]:
    ids = {i for i in user_ids if i}
    return {u.pk: u.get_full_name() or u.email for u in get_user_model().objects.filter(pk__in=ids)} if ids else {}


def area_out(a: ProductArea, names: dict[int, str]) -> dict:
    return {"key": a.key, "name": a.name, "description": a.description, "status": a.status,
            "matchers": a.matchers or {}, "provenance": a.provenance, "evidence": a.evidence or [],
            "kind": a.kind, "added_by": names.get(a.added_by_id, ""),
            "changed_by": names.get(a.changed_by_id, ""), "changed_at": a.changed_at,
            "entity": f"area:{a.product.slug}/{a.key}"}


def _area_changed(a: ProductArea) -> dict:
    return area_out(a, _names([a.added_by_id, a.changed_by_id]))


def products_out(request: HttpRequest, products) -> list[dict]:
    """`products` (a queryset) with their areas: who may change them and every name read once, however many there are."""
    found = list(products.prefetch_related(
        Prefetch("areas", ProductArea.objects.select_related("product").order_by("key"))))
    areas = [a for p in found for a in p.areas.all()]
    names = _names([x for a in areas for x in (a.added_by_id, a.changed_by_id)])
    actor, _why = actor_mod.resolve(request)
    managed = actor.managed({p.workspace_id for p in found}) if actor is not None else set()
    return [{"slug": p.slug, "name": p.name, "workspace": p.workspace_id, "repos": list(p.repos or []),
             "description": p.description, "may_manage": p.workspace_id in managed,
             "areas": [area_out(a, names) for a in p.areas.all()]} for p in found]


def product_out(request: HttpRequest, p: Product) -> dict:
    return products_out(request, Product.objects.filter(pk=p.pk))[0]


def _refused(e: Exception, title: str = "The area was not changed") -> ProblemError:
    status = 409 if isinstance(e, services.AreaConflict) else 422
    return ProblemError(status, title, type_=TYPE_CONFLICT if status == 409 else TYPE_VALIDATION,
                        detail=str(e))


@router.get("/products", response=list[ProductOut], summary="The products your workspaces own, with their areas")
@gate("member")  # products of the workspaces in scope the caller is a member of
def list_products(request: HttpRequest) -> list[dict]:
    """Every product owned by a workspace in scope (pinned: it and the ones below it you are in; unpinned: your one
    organisation's), each with its areas (live and retired) and whether you may change them."""
    return products_out(request, services.visible(request.user, wsvc.request_workspace_slugs(request)))


@router.post("/products", response={201: ProductOut, **refusals(403, 409, 422)},
             summary="Add a product to a workspace you manage")
@gate("brain.manage", setting=True)  # brain.actor, as create_product_area
def create_product(request: HttpRequest, payload: ProductIn) -> Status:
    """A product people use, owned by `workspace`: what its areas, numbers and reports hang on. Name the connected
    `site` it reports as, if it has one; otherwise make it a key (`mint_product_key`). Owners and admins of the
    workspace only."""
    actor = actor_mod.of(request)
    pin = getattr(request, "workspace_slug", None)   # a workspace the address names: never write outside it
    if (pin and pin != payload.workspace) or not actor.may_manage(payload.workspace):
        raise ProblemError(403, "Only an owner or admin of the workspace may add a product to it", type_=TYPE_FORBIDDEN)
    actor_mod.note(request, actor)
    try:
        p = services.create_product(workspace_id=payload.workspace, slug=payload.slug, name=payload.name,
                                    description=payload.description, repos=payload.repos, site=payload.site)
    except services.AreaError as e:
        raise _refused(e, "The product was not added") from e
    return Status(201, product_out(request, p))


@router.patch("/products/{slug}", response={200: ProductOut, **refusals(403, 404, 422)},
              summary="Change a product: its name, description, repositories, host site, responsible agent or owner")
@gate("brain.manage", setting=True)
def update_product(request: HttpRequest, slug: str, payload: ProductPatchIn) -> dict:
    """Only what is given changes. `site` links a host site of the product's workspace: requests that site signs
    with its own key may then report for this product and read its areas and numbers back; "" unlinks it, at once.
    `responder` is the agent canopy gives the product's problems to, one of its organisation; "" is canopy's default.
    `owner` is the member of its workspace, by email, who is asked the questions of what Brain finds has to change in it;
    "" for nobody: what was found is then only listed.
    Owners and admins of the product's workspace only."""
    p = _product(request, slug)
    _manager(request, p)
    try:
        services.edit_product(p, **payload.model_dump(exclude_unset=True))
    except services.AreaError as e:
        raise _refused(e, "The product was not changed") from e
    return product_out(request, p)


@router.get("/products/{slug}/connection", response={200: ProductConnectionOut, **refusals(403, 404)},
            summary="How a product reports to canopy: its host site, its keys, its last report")
@gate("brain.manage")
def get_product_connection(request: HttpRequest, slug: str) -> dict:
    """Owners and admins of the product's workspace only. `built_in` is canopy itself: it counts its own use every hour
    and `last_report_at` is the latest count."""
    p = _product(request, slug)
    _manager(request, p)
    site = p.site if p.site_id and p.site.revoked_at is None else None
    built_in = p.built_in
    last, via = p.last_report_at, p.last_report_via
    if built_in:
        last = p.reports.filter(source=AreaWeek.CANOPY).aggregate(at=Max("received_at"))["at"]
        via = "built_in" if last else ""
    return {"product": p.slug, "built_in": built_in, "site": site.name if site else "",
            "sites": sorted(services.sites_of(p.workspace_id).values_list("name", flat=True)),
            "keys": p.keys.filter(revoked_at__isnull=True).count(),
            "last_report_at": last, "last_report_via": via}


@router.get("/products/{slug}", response={200: ProductOut, **refusals(404)}, summary="One product and its areas")
@gate("member")  # a member of the product's workspace (an owner or admin above it inherits that)
def get_product(request: HttpRequest, slug: str) -> dict:
    """The product, its owning workspace and repos, and every area: its status, kind (a feature, or a foundation the others
    stand on), description, matchers (code, docs, routes, MCP tools, events, agents), where it came from and its
    evidence."""
    return product_out(request, _product(request, slug))


@router.get("/products/{slug}/changes", response={200: list[AreaChangeOut], **refusals(404)},
            summary="Every change to a product's areas, newest first")
@gate("member")  # a member of the product's workspace
def list_product_area_changes(request: HttpRequest, slug: str, area: str = "", limit: int = 100) -> list[dict]:
    """The append-only log of the product's areas: what was added, edited, retired or brought back,
    by whom (and the agent that acted for them), before and after."""
    p = _product(request, slug)
    rows = AreaChange.objects.filter(product=p).order_by("-at", "-pk")
    if area:
        rows = rows.filter(area_key=area)
    rows = list(rows[:max(1, min(limit, 500))])
    names = _names([x for r in rows for x in (r.by_id, r.by_for_id)])
    return [{"area_key": r.area_key, "action": r.action, "via": r.via, "by": names.get(r.by_id, ""),
             "agent": r.agent_slug, "by_for": names.get(r.by_for_id, ""), "before": r.before, "after": r.after,
             "at": r.at} for r in rows]


@router.post("/products/{slug}/areas", response={201: ProductAreaOut, **refusals(403, 404, 409, 422)},
             summary="Add an area to a product")
@gate("brain.manage", setting=True)  # brain.actor: a person, or an admin agent in its own turn; both manage there
def create_product_area(request: HttpRequest, slug: str, payload: ProductAreaIn) -> Status:
    """A new area of the product, live at once. Ground it in code (`matchers.code`) and say how its use is seen (routes,
    MCP tools, events, agents). `kind` says whether people choose it (`feature`) or the others stand on it
    (`foundation`: sign-in, agent access), which is judged by whether it works. A retired key is never reused."""
    p = _product(request, slug)
    actor = _manager(request, p)
    try:
        a = services.create(p, actor, key=payload.key, name=payload.name, description=payload.description,
                            matchers=payload.matchers, evidence=payload.evidence, kind=payload.kind,
                            provenance=payload.provenance)
    except services.AreaError as e:
        raise _refused(e) from e
    return Status(201, _area_changed(a))


@router.patch("/products/{slug}/areas/{key}", response={200: ProductAreaOut, **refusals(403, 404, 409, 422)},
              summary="Change an area's name, description, kind, matchers or evidence")
@gate("brain.manage", setting=True)  # brain.actor, as create
def update_product_area(request: HttpRequest, slug: str, key: str, payload: ProductAreaPatchIn) -> dict:
    """Change the area (its key never changes). What you change stays as you put it when the product's manifest is next
    imported."""
    p = _product(request, slug)
    actor = _manager(request, p)
    try:
        a = services.edit(_area(p, key), actor, name=payload.name, description=payload.description,
                          matchers=payload.matchers, evidence=payload.evidence, kind=payload.kind)
    except services.AreaError as e:
        raise _refused(e) from e
    return _area_changed(a)


@router.post("/products/{slug}/areas/{key}/retire", response={200: ProductAreaOut, **refusals(403, 404, 409)},
             summary="Retire an area")
@gate("brain.manage", setting=True)  # brain.actor, as create
def retire_product_area(request: HttpRequest, slug: str, key: str) -> dict:
    """The area is gone from the product: kept, with its numbers, and its key never reused."""
    p = _product(request, slug)
    actor = _manager(request, p)
    try:
        a = services.retire(_area(p, key), actor)
    except services.AreaError as e:
        raise _refused(e) from e
    return _area_changed(a)


@router.post("/products/{slug}/import", response={200: ManifestImportOut, **refusals(403, 404, 422)},
             summary="Import a product's area manifest")
@gate("brain.manage", setting=True)  # brain.actor, as create
def import_product_areas(request: HttpRequest, slug: str, payload: ManifestImportIn) -> dict:
    """Read the product's `.canopy/product-areas.yaml` (YAML or JSON) and apply what is different: areas it names for
    the first time, changes to held ones, and held ones it no longer names (retired; naming one again brings it back).
    It takes effect at once and is in `list_product_area_changes`. What a person changed, added or retired in canopy is
    left alone (`kept`, `retired`)."""
    p = _product(request, slug)
    actor = _manager(request, p)
    try:
        got = services.import_manifest(p, actor, payload.manifest)
    except mf.ManifestError as e:
        raise ProblemError(422, "The manifest was not imported", type_=TYPE_VALIDATION, detail=str(e)) from e
    return got.out(p.slug)


@router.post("/products/{slug}/area-usage", response={200: AreaUsageStoredOut, **refusals(403, 404, 422)},
             summary="Store a product's weekly area usage (counts only)")
@gate("brain.manage", kind="telemetry")  # brain.actor: a person, or an admin agent in its own turn (the weekly pull)
def post_area_usage(request: HttpRequest, slug: str, payload: AreaUsageIn) -> dict:
    """One week of the product's area numbers, as its `GET /api/analytics/area-usage` returns them: counts per area
    from the closed metrics (requests, actions, people, sessions, errors, error_classes, p95_ms, views, top_share_pct),
    `items` for an area that is a list people pick from (each item's `opened`, `stayed`, `blocked`), and
    `unmapped.requests`. Anything else is refused: an unknown field or metric, a value that is not a
    non-negative int, an error class that is not a class name. Posting a week again replaces all of it. Areas canopy holds no
    live area for are not stored (`unknown`): import the manifest first."""
    p = _product(request, slug)
    _manager(request, p)
    try:
        got = usage.ingest(p, payload.model_dump())
    except (usage.UsageError, ValidationError) as e:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION,
                           detail=str(getattr(e, "message", e))) from e
    return got.out(p.slug)


@router.get("/products/{slug}/area-usage", response={200: ProductUsageOut, **refusals(404)},
            summary="A product's weekly area usage")
@gate("member")  # a member of the product's workspace: counts only
def get_area_usage(request: HttpRequest, slug: str, weeks: int = 8) -> dict:
    """The last `weeks` (1-26) Monday weeks of the product's area numbers, oldest first: every metric it has, per area
    (canopy's own counts or the product's report; the product's own wins where both exist), the part that was people and
    the part that was agents, the error classes, and the counts of each item where an area reports them; with what each
    metric counts and how each week was counted.
    Counts only: no person, no id, no words."""
    p = _product(request, slug)
    return usage.product_usage(p, weeks)


def _agent_ref(agent) -> dict | None:
    return {"slug": agent.slug, "name": agent.name or agent.slug} if agent is not None else None


def _holder(p: ProductProblem, names: dict[int, str]) -> str:
    """Who has an open problem now, by name; "" when nobody does."""
    inv = p.investigation
    if p.status != p.OPEN or inv is None:
        return ""
    if inv.status == inv.ESCALATED:
        return names.get(inv.handler_id, "")
    return (inv.agent.name or inv.agent.slug) if inv.agent else ""


def _problem_out(p: ProductProblem, names: dict[int, str]) -> dict:
    inv = p.investigation
    person = inv is not None and inv.status == inv.ESCALATED
    return {"id": p.pk, "kind": p.kind, "source": p.source, "type": p.type, "file": p.file, "function": p.function,
            "line": p.line, "area": p.area_key, "frames": p.frames, "request_id": p.request_id, "count": p.count,
            "days": problems.shown_days(p),
            "first_seen_at": p.first_seen_at, "last_seen_at": p.last_seen_at, "first_release": p.first_release,
            "last_release": p.last_release, "status": p.status, "why": p.why, "returns": p.returns,
            "decided_at": p.decided_at, "decided_by": names.get(p.decided_by_id, ""), "decided_note": p.decided_note,
            "waits_for_release": bool(p.fixed_after_release), "investigation": inv.pk if inv else None,
            "investigation_status": inv.status if inv else "", "held_by": _holder(p, names),
            "with_person": person, "asked_for": inv.ask if person else ""}


def _problems_out(rows) -> list[dict]:
    names = _names([x for p in rows for x in (p.decided_by_id, p.investigation.handler_id if p.investigation else None)])
    return [_problem_out(p, names) for p in rows]


@router.get("/products/{slug}/problems", response={200: ProductProblemsOut, **refusals(404, 409)},
            summary="A product's problems: the errors it reports, one row each, and whether it is reporting")
@gate("member")  # a member of the product's workspace: code locations and counts, never what an error said
def list_product_problems(request: HttpRequest, slug: str,
                          status: Literal["open", "fixed", "ignored"] = "open",
                          since_release: str = Query("", max_length=64)) -> dict:
    """What is wrong with the product now: each kind of error it reported (its class, where in the code, how often, the
    trend, the code path of the latest time), who has it, and its state. `state` says whether canopy is hearing from the
    product at all: `never`, `reporting`, or `stopped`, which is not healthy however short the list; `parts` says it for
    its website and its background worker apart. canopy holds no
    error's message. The latest 200, most recent first.

    After a deploy, `since_release` (the commit deployed, or its first 7 characters or more) answers what is wrong since
    it: every error that happened since that release was first heard from, whatever its status, those canopy had never
    seen first (`new_since_release`), and `since` counts them. canopy's own errors are product `canopy`: everything
    canopy-web logs at ERROR or above. 409 `release_not_heard` while canopy has not heard from that release, so an empty
    list with `since.running` is a clean one; a product reports every five minutes, errors or not. Ask with your own merged
    commit: when it went out inside a later release, the answer is since the first release that holds it
    (`since.release`; `since.for_commit` is then the commit you asked with, and `since.running` says what runs now holds
    it). What runs now is the release of the latest report, from the website or the worker. canopy can tell that only for a product whose public GitHub repository it knows (itself, or one named
    `owner/name` in its `repos`) and a recent commit; else the refusal names the live release, to ask with if it holds
    yours."""
    p = _product(request, slug)
    feed = ErrorFeed.objects.filter(product=p).first()
    rows = ProductProblem.objects.filter(product=p)
    counts = dict(rows.values_list("status").annotate(n=Count("pk")).order_by())
    since = holding = None
    if since_release:
        since = problems.release_heard(feed, since_release)
        if since is None and (holding := release_commits.first_holding(p, feed, since_release)):
            since = holding.release, holding.heard
        if since is None:
            raise ProblemError(
                409, f"{p.name} has not reported from release {since_release}", type_=TYPE_CONFLICT,
                detail=f"The latest release it reported from is {feed.release if feed and feed.release else 'unknown'}. "
                       "Commits merged together go out as one release, so yours may be in that one: if `git merge-base "
                       "--is-ancestor <your commit> <that release>` says so, ask with that release. It reports every five "
                       "minutes, so just after a deploy ask again in a few; otherwise that release is not running, or its "
                       "name was cut too short to tell.",
                members={"error": "release_not_heard"})
        shown = problems.seen_since(p, feed, *since)
    else:
        shown = list(rows.filter(status=status).select_related("investigation__agent")[:200])
    listed = _problems_out(shown[:200])
    if since:
        for row, out in zip(shown, listed, strict=False):
            out["new_since_release"] = problems.is_new_since(row, feed, *since)
    agent = problem_work.responder(p)
    return {"product": p.slug, "name": p.name, "workspace": p.workspace_id, "may_manage": _may_manage(request, p),
            "state": problems.state_of(feed), "built_in": p.built_in, "parts": problems.parts_of(feed),
            "last_report_at": feed.last_report_at if feed else None,
            "last_test_at": feed.last_test_at if feed else None, "release": feed.release if feed else "",
            "responder": _agent_ref(agent), "responder_chosen": bool(agent and p.responder_id == agent.pk),
            "owner": p.owner.email if p.owner_id else "",
            "open": counts.get("open", 0), "fixed": counts.get("fixed", 0), "ignored": counts.get("ignored", 0),
            "full": not counts.get("fixed") and sum(counts.values()) >= problems.MOST_PROBLEMS,
            "quiet_days": problems.shown_quiet_days(feed), "problems": listed,
            "since": since and {"release": since[0], "first_heard_at": since[1],
                                "for_commit": since_release if holding else "",
                                "running": holding.running if holding else feed.release == since[0], "seen": len(shown),
                                "new": sum(problems.is_new_since(row, feed, *since) for row in shown)}}


@router.post("/products/{slug}/problems/{problem_id}/decide",
             response={200: ProductProblemOut, **refusals(403, 404, 422)},
             summary="Mark a product's problem fixed, ignored or open")
@gate("brain.manage", setting=True)  # brain.actor: a person, or an admin agent in its own turn
def decide_product_problem(request: HttpRequest, slug: str, problem_id: int, payload: ProblemDecideIn) -> dict:
    """`fixed`: it opens again if it happens again; with `next_release`, only once the product runs a newer release than
    now (422 when the product does not say its release). `ignored`: only counted, until it happens far more than usual.
    `open`: give it to the product's agent again. Fixing or ignoring ends its investigation and closes the alert.
    An agent does not mark an error `fixed` here (422): it resolves its investigation, which asks what it changed."""
    p = _product(request, slug)
    actor = _manager(request, p)
    row = ProductProblem.objects.filter(product=p, pk=problem_id).first()
    if row is None:
        raise ProblemError(404, "No such problem", type_=TYPE_NOT_FOUND)
    if actor.agent is not None and payload.status == "fixed" and row.kind != ProductProblem.SILENCE:
        how = (f"an agent closes it with `resolve_failure_investigation` (investigation_id {row.investigation_id}), saying "
               "what it changed and whether it can happen again; or marks it `ignored` when it is expected and harmless"
               if row.status == ProductProblem.OPEN and row.investigation_id else
               "only a person marks an error fixed here. Ignored, it is only counted: leave it so, or set it `open` and "
               "end its investigation with `resolve_failure_investigation`")
        raise ProblemError(422, "The problem was not changed", type_=TYPE_VALIDATION, detail=how)
    try:
        row = problem_work.decide(row, payload.status, by=actor.user, note=payload.note, next_release=payload.next_release)
    except ValueError as e:
        raise ProblemError(422, "The problem was not changed", type_=TYPE_VALIDATION, detail=str(e)) from e
    return _problems_out([row])[0]


def _key_out(k: ProductKey, names: dict[int, str]) -> dict:
    return {"id": k.pk, "product": k.product.slug, "label": k.label, "created_by": names.get(k.created_by_id, ""),
            "created_at": k.created_at, "last_used_at": k.last_used_at, "revoked_at": k.revoked_at}


@router.get("/products/{slug}/keys", response={200: list[ProductKeyOut], **refusals(403, 404)},
            summary="A product's keys for the product API (never their values)")
@gate("brain.manage")
def list_product_keys(request: HttpRequest, slug: str) -> list[dict]:
    """The keys the product uses to report to canopy (`/api/product/v1/`): when each was made, last used, revoked.
    Owners and admins of the product's workspace only."""
    p = _product(request, slug)
    _manager(request, p)
    keys = list(p.keys.all())
    names = _names([k.created_by_id for k in keys])
    return [_key_out(k, names) for k in keys]


@router.post("/products/{slug}/keys", response={201: ProductKeyMintedOut, **refusals(403, 404)},
             summary="Make a key for the product to report to canopy with")
@gate("brain.manage", setting=True)
def mint_product_key(request: HttpRequest, slug: str, payload: ProductKeyIn) -> Status:
    """A new key for the product's own API (`/api/product/v1/`): it reports the product's weekly area usage, sends
    its manifest and reads its own areas and numbers back, and nothing else. The value is returned ONCE: put it straight
    into the product's own secrets. Owners and admins of the product's workspace only, from a credential that may mint
    one (a browser session or a personal access token)."""
    p = _product(request, slug)
    from apps.tokens.middleware import minting_refusal  # noqa: PLC0415 — the one minting rule, read where it is used

    refused = minting_refusal(request)
    if refused:
        raise ProblemError(403, "This credential may not make a key", type_=TYPE_FORBIDDEN, detail=refused)
    actor = _manager(request, p)
    key, raw = ProductKey.mint(p, by=actor.user, label=payload.label)
    return Status(201, {**_key_out(key, _names([key.created_by_id])), "key": raw})


@router.post("/products/{slug}/keys/{key_id}/revoke", response={200: ProductKeyOut, **refusals(403, 404)},
             summary="Revoke one of a product's keys")
@gate("brain.manage", setting=True)
def revoke_product_key(request: HttpRequest, slug: str, key_id: int) -> dict:
    """The key stops working at once. Owners and admins of the product's workspace only."""
    p = _product(request, slug)
    _manager(request, p)
    key = p.keys.filter(pk=key_id).first()
    if key is None:
        raise ProblemError(404, "No such key", type_=TYPE_NOT_FOUND)
    if key.revoked_at is None:
        key.revoked_at = timezone.now()
        key.save(update_fields=["revoked_at"])
    return _key_out(key, _names([key.created_by_id]))


@router.post("/me/page-views", response={200: PageViewsOut, **refusals(403)},
             summary="Record the pages your browser showed (route patterns only)")
@gate("self", kind="telemetry")  # the person's own browser session: facts with them as the actor; never a token
def record_page_views(request: HttpRequest, payload: PageViewsIn) -> dict:
    """The SPA's batch of page views: each a page's route PATTERN (one of the SPA's pages, `/w/:workspace/brain`),
    the workspace it was in and how many times. A pattern that is not a page, or a workspace you are not in, is
    dropped. Stored as `page.view` facts (you as the actor, the pattern and a count; never a URL, an id or a query):
    what canopy's own product areas count their views from."""
    if kinds.of_request(request) is not kinds.KINDS[kinds.SESSION]:
        raise ProblemError(403, "Page views come from a browser session", type_=TYPE_FORBIDDEN)
    mine = set(wsvc.user_workspace_slugs(request.user))
    recorded = 0
    for view in payload.views:
        if view.route not in page_routes.PAGES or view.workspace not in mine:
            continue
        activity.emit(activity.PAGE_VIEW, workspace=view.workspace, actor=request.user, surface="ui",
                      meta={"route": view.route, "n": view.n})
        recorded += 1
    return {"recorded": recorded}
