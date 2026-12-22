"""Changing a product's areas: create, edit, retire, import a manifest as proposals, and decide a proposal. Every change
writes one `AreaChange` (who, for whom, before, after), in the same transaction as the change.

Who may: the caller `brain.actor` resolves (a person as themselves, or an admin agent in its own turn a person answers
for), where both may manage learning in the product's workspace (`actor.may_manage`: its owners and admins, and an
ancestor's). The routes ask that; this module takes the actor as given. An import never changes an area: it proposes,
and a person or an admin agent confirms or rejects each proposal (`decide`)."""
from __future__ import annotations

from dataclasses import dataclass

from canopy_sdk.products import manifest_version
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.agents.models import Agent
from apps.tokens.models import AppCredential
from apps.workspaces import permissions as perms
from apps.workspaces.models import Workspace

from . import manifest as mf
from . import vocabulary as v
from .models import AreaChange, Product, ProductArea


class AreaError(ValueError):
    """A change that cannot be made: the message says why."""


class AreaConflict(AreaError):
    """The change conflicts with what is held (a key taken, nothing to decide)."""


class ProductTaken(AreaConflict):
    """Another product has the slug."""


def _repos(raw) -> list[str]:
    out = [str(r).strip() for r in raw or []]
    if any(not v.MATCHER.match(r) for r in out):
        raise AreaError("repos are repository names")
    return list(dict.fromkeys(out))


def sites_of(workspace_id: str):
    """The live host sites a product of `workspace_id` may speak as."""
    return AppCredential.objects.filter(workspace_id=workspace_id, revoked_at__isnull=True)


def _site(workspace_id: str, name: str):
    name = (name or "").strip()
    if not name:
        return None
    site = sites_of(workspace_id).filter(name=name).first()
    if site is None:
        raise AreaError(f"{workspace_id} has no host site named {name!r}: connect it in Settings › Host sites")
    return site


def _responder(product: Product, slug: str) -> Agent | None:
    """The agent to give the product's problems to: one of its own organisation (`problem_work.responder`)."""
    from . import problem_work  # noqa: PLC0415 — it reaches the harness, which reaches this app

    if not (slug or "").strip():
        return None
    agent = Agent.objects.filter(slug=slug.strip()).first()
    if agent is None or not problem_work.in_organisation(product.workspace_id, agent):
        raise AreaError(f"no agent {slug.strip()!r} in this product's organisation")
    return agent


def create_product(*, workspace_id: str, slug: str, name: str, description: str = "", repos=None,
                   site: str = "") -> Product:
    if not v.is_key(slug or ""):
        raise AreaError("slug is kebab-case")
    name, description = _texts(name, description)
    try:
        with transaction.atomic():
            return Product.objects.create(slug=slug, name=name, description=description, repos=_repos(repos),
                                          workspace_id=workspace_id, site=_site(workspace_id, site))
    except IntegrityError as e:
        raise ProductTaken(f"the slug {slug!r} is taken; choose another") from e


def edit_product(product: Product, *, name=None, description=None, repos=None, site=None, responder=None) -> Product:
    """Change what is given; `site` is a host site's name, "" to unlink; `responder` an agent's slug, "" for canopy's
    default."""
    if name is not None or description is not None:
        product.name, product.description = _texts(product.name if name is None else name,
                                                   product.description if description is None else description)
    if repos is not None:
        product.repos = _repos(repos)
    if site is not None:
        product.site = _site(product.workspace_id, site)
    if responder is not None:
        product.responder = _responder(product, responder)
    product.save(update_fields=["name", "description", "repos", "site", "responder", "updated_at"])
    return product


def readable_slugs(user, slugs) -> set[str]:
    """Of `slugs`, the workspaces whose products `user` may see (any member, roles read once)."""
    return set(perms.slugs_with(user, perms.READ, within=set(slugs)))


def visible(user, slugs) -> list[Product]:
    """The products owned by `slugs` that `user` may see."""
    return list(Product.objects.filter(workspace_id__in=sorted(readable_slugs(user, slugs))).order_by("slug"))


def owned_by_tree(slug: str) -> list[Product]:
    """The products owned by `slug` or a workspace above it: what a Brain run aimed at `slug` may read the numbers
    of."""
    ws = Workspace.objects.filter(slug=slug).first()
    if ws is None:
        return []
    return list(Product.objects.filter(workspace_id__in=sorted({slug, *ws.ancestor_slugs()})).order_by("slug"))


def state_of(area: ProductArea | None) -> dict | None:
    if area is None:
        return None
    return {"name": area.name, "description": area.description, "status": area.status, "matchers": area.matchers,
            "provenance": area.provenance, "evidence": area.evidence, "pending": area.pending}


def _log(product: Product, key: str, action: str, actor, *, via: str, before=None, after=None) -> None:
    agent = getattr(actor, "agent", None)
    AreaChange.objects.create(product=product, area_key=key, action=action, via=via, by=actor.user,
                              agent_slug=agent.slug if agent is not None else "",
                              by_for=actor.person if agent is not None else None, before=before, after=after)


def _evidence(raw) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 50:
        raise AreaError("evidence is a list of at most 50 references")
    out = []
    for ref in raw:
        if not isinstance(ref, str) or not v.MATCHER.match(ref):
            raise AreaError(f"evidence {str(ref)[:60]!r} is a reference (code:<path>, doc:<path>, finding:<id>), "
                            "never words")
        out.append(ref)
    return out


def _texts(name, description) -> tuple[str, str]:
    try:
        return (mf._text(name, "name", mf.NAME_MAX, required=True),
                mf._text(description, "description", mf.DESCRIPTION_MAX))
    except mf.ManifestError as e:
        raise AreaError(str(e)) from e


@transaction.atomic
def create(product: Product, actor, *, key: str, name: str, description: str = "", matchers=None, evidence=None,
           propose: bool = False, provenance: str = ProductArea.PERSON) -> ProductArea:
    """A new area: confirmed at once, or `propose`d for an owner to decide. A key held before (retired too) is refused."""
    if not v.is_key(key or "") or key == v.UNMAPPED:
        raise AreaError("key is kebab-case")
    if ProductArea.objects.filter(product=product, key=key).exists():
        raise AreaConflict(f"{product.slug} already has an area {key!r} (a retired key is never reused)")
    if provenance not in dict(ProductArea.PROVENANCES):
        raise AreaError("provenance is manifest, usage or person")
    name, description = _texts(name, description)
    try:
        matchers = v.check_matchers(matchers)
    except ValueError as e:
        raise AreaError(str(e)) from e
    now = timezone.now()
    area = ProductArea.objects.create(
        product=product, key=key, name=name, description=description, matchers=matchers,
        evidence=_evidence(evidence), provenance=provenance,
        status=ProductArea.PROPOSED if propose else ProductArea.CONFIRMED, proposed_by=actor.user,
        decided_by=None if propose else actor.user, decided_at=None if propose else now)
    _log(product, key, AreaChange.PROPOSED if propose else AreaChange.CREATED, actor, via="create",
         after=state_of(area))
    return area


@transaction.atomic
def edit(area: ProductArea, actor, *, name=None, description=None, matchers=None, evidence=None) -> ProductArea:
    """Change an area that is not retired, at once. A pending proposal stays for its own decision."""
    if area.status == ProductArea.RETIRED:
        raise AreaConflict("a retired area is not edited")
    before = state_of(area)
    if name is not None or description is not None:
        area.name, area.description = _texts(area.name if name is None else name,
                                             area.description if description is None else description)
    if matchers is not None:
        try:
            area.matchers = v.check_matchers(matchers)
        except ValueError as e:
            raise AreaError(str(e)) from e
    if evidence is not None:
        area.evidence = _evidence(evidence)
    area.save()
    _log(area.product, area.key, AreaChange.EDITED, actor, via="edit", before=before, after=state_of(area))
    return area


@transaction.atomic
def retire(area: ProductArea, actor) -> ProductArea:
    if area.status == ProductArea.RETIRED:
        raise AreaConflict("already retired")
    before = state_of(area)
    area.status, area.pending = ProductArea.RETIRED, None
    area.decided_by, area.decided_at = actor.user, timezone.now()
    area.save()
    _log(area.product, area.key, AreaChange.RETIRED, actor, via="retire", before=before, after=state_of(area))
    return area


@transaction.atomic
def import_manifest(product: Product, actor, raw, *, via: str = "import") -> mf.Diff:
    """Read `raw` (CONTRACT §1) and propose the difference: a new area is held as `proposed`; a change to an area, or
    an area the manifest no longer names, waits in its `pending` for a decision. An area still proposed takes the
    manifest's words in place. Nothing confirmed changes until someone decides."""
    parsed = mf.parse(raw)
    if parsed.product != product.slug:
        raise mf.ManifestError(f"this manifest is for {parsed.product!r}, not {product.slug!r}")
    areas = list(ProductArea.objects.select_for_update().filter(product=product))
    got = mf.diff(areas, parsed)
    by_key = {a.key: a for a in areas}
    for spec in got.new:
        area = ProductArea.objects.create(product=product, key=spec.key, name=spec.name,
                                          description=spec.description, matchers=spec.matchers,
                                          provenance=ProductArea.MANIFEST, status=ProductArea.PROPOSED,
                                          evidence=[f"code:{c}" for c in spec.matchers.get("code", [])][:20],
                                          proposed_by=actor.user)
        _log(product, spec.key, AreaChange.PROPOSED, actor, via=f"{via}:new", after=state_of(area))
    for _held, spec in got.changed:
        area = by_key[spec.key]
        before = state_of(area)
        want = {"name": spec.name, "description": spec.description, "matchers": spec.matchers, "retire": False,
                "provenance": ProductArea.MANIFEST}
        if area.pending == want:
            continue
        if area.status == ProductArea.PROPOSED:
            area.name, area.description, area.matchers, area.pending = (spec.name, spec.description, spec.matchers,
                                                                        None)
        else:
            area.pending = want
        area.save()
        _log(product, spec.key, AreaChange.PROPOSED, actor, via=f"{via}:changed", before=before,
             after=state_of(area))
    for spec in got.gone:
        area = by_key[spec.key]
        if (area.pending or {}).get("retire"):
            continue
        before = state_of(area)
        area.pending = {"retire": True, "provenance": ProductArea.MANIFEST}
        area.save()
        _log(product, spec.key, AreaChange.PROPOSED, actor, via=f"{via}:gone", before=before, after=state_of(area))
    product.name = parsed.name or product.name
    product.manifest_sha = sha_of(raw)
    product.save(update_fields=["name", "manifest_sha", "updated_at"])
    return got


def sha_of(raw) -> str:
    return manifest_version(raw)


@dataclass(frozen=True)
class SystemActor:
    """canopy-web itself, importing its own manifest (`scheduler`): no person, no agent."""

    user: object = None
    person: object = None
    agent: object = None


CONFIRM, REJECT = "confirm", "reject"


def has_proposal(area: ProductArea) -> bool:
    return area.status == ProductArea.PROPOSED or bool(area.pending)


@transaction.atomic
def decide(area: ProductArea, actor, decision: str) -> ProductArea | None:
    """Confirm or reject what is proposed for `area`: a proposed area (confirmed, or rejected and removed: the log
    keeps it), or its pending change (applied, or dropped). Returns the area, or None when a rejection removed it."""
    if decision not in (CONFIRM, REJECT):
        raise AreaError("decision is confirm or reject")
    if not has_proposal(area):
        raise AreaConflict("nothing is proposed for this area")
    before = state_of(area)
    now = timezone.now()
    action = AreaChange.CONFIRMED if decision == CONFIRM else AreaChange.REJECTED
    if area.pending:
        change, area.pending = area.pending, None
        if decision == CONFIRM:
            if change.get("retire"):
                area.status = ProductArea.RETIRED
            else:
                area.name = change.get("name", area.name)
                area.description = change.get("description", area.description)
                area.matchers = change.get("matchers", area.matchers)
                area.provenance = change.get("provenance", area.provenance)
        area.decided_by, area.decided_at = actor.user, now
        area.save()
    elif decision == CONFIRM:
        area.status, area.decided_by, area.decided_at = ProductArea.CONFIRMED, actor.user, now
        area.save()
    else:
        product, key = area.product, area.key
        area.delete()
        _log(product, key, action, actor, via="decide", before=before, after=None)
        return None
    _log(area.product, area.key, action, actor, via="decide", before=before, after=state_of(area))
    return area
