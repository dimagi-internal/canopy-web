"""Changing a product's areas: create, edit, retire, and import the product's manifest. Every change takes effect at once
and writes one `AreaChange` (who, for whom, before, after), in the same transaction.

Who may: the caller `brain.actor` resolves (a person as themselves, or an admin agent in its own turn a person answers
for), where both may manage learning in the product's workspace (`actor.may_manage`: its owners and admins, and an
ancestor's); and the product itself, its own manifest (`product_api`). The routes ask that; this module takes the actor
as given. Nobody confirms an import: the list is kept from the product's code, and a person who disagrees changes the
area, which an import then leaves alone (`manifest.merged`)."""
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
    """The change conflicts with what is held (a key taken, an area retired)."""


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
    return {"name": area.name, "description": area.description, "kind": area.kind, "status": area.status,
            "matchers": area.matchers, "provenance": area.provenance, "evidence": area.evidence}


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


def _check_kind(kind: str) -> None:
    if kind not in v.AREA_KINDS:
        raise AreaError(f"kind is {' or '.join(v.AREA_KINDS)}")


@transaction.atomic
def create(product: Product, actor, *, key: str, name: str, description: str = "", matchers=None, evidence=None,
           kind: str = v.FEATURE, provenance: str = ProductArea.PERSON) -> ProductArea:
    """A new area. A key held before (retired too) is refused."""
    if not v.is_key(key or "") or key == v.UNMAPPED:
        raise AreaError("key is kebab-case")
    if ProductArea.objects.filter(product=product, key=key).exists():
        raise AreaConflict(f"{product.slug} already has an area {key!r} (a retired key is never reused)")
    if provenance not in dict(ProductArea.PROVENANCES):
        raise AreaError("provenance is manifest, usage or person")
    _check_kind(kind)
    name, description = _texts(name, description)
    try:
        matchers = v.check_matchers(matchers)
    except ValueError as e:
        raise AreaError(str(e)) from e
    area = ProductArea.objects.create(
        product=product, key=key, name=name, description=description, kind=kind, matchers=matchers,
        evidence=_evidence(evidence), provenance=provenance, proposed_by=actor.user, decided_by=actor.user,
        decided_at=timezone.now())
    _log(product, key, AreaChange.CREATED, actor, via="create", after=state_of(area))
    return area


@transaction.atomic
def edit(area: ProductArea, actor, *, name=None, description=None, matchers=None, evidence=None,
         kind=None) -> ProductArea:
    """Change an area that is not retired. What is changed here stays as it is when the product's manifest is next
    imported (`manifest.merged`)."""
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
    if kind is not None:
        _check_kind(kind)
        area.kind = kind
    if state_of(area) == before:
        return area
    area.decided_by, area.decided_at = actor.user, timezone.now()
    area.save()
    _log(area.product, area.key, AreaChange.EDITED, actor, via="edit", before=before, after=state_of(area))
    return area


@transaction.atomic
def retire(area: ProductArea, actor) -> ProductArea:
    if area.status == ProductArea.RETIRED:
        raise AreaConflict("already retired")
    before = state_of(area)
    area.status = ProductArea.RETIRED
    area.decided_by, area.decided_at = actor.user, timezone.now()
    area.save()
    _log(area.product, area.key, AreaChange.RETIRED, actor, via="retire", before=before, after=state_of(area))
    return area


def _dropped(product: Product) -> frozenset[str]:
    """The retired areas a manifest retired, by the last word in each one's log: a manifest may bring those back."""
    keys = ProductArea.objects.filter(product=product, status=ProductArea.RETIRED).values_list("key", flat=True)
    last = {}
    for key, via in AreaChange.objects.filter(product=product, area_key__in=list(keys)).order_by(
            "pk").values_list("area_key", "via"):
        last[key] = via
    return frozenset(k for k, via in last.items() if via.endswith(":gone"))


@transaction.atomic
def import_manifest(product: Product, actor, raw, *, via: str = "import") -> mf.Diff:
    """Read `raw` (CONTRACT §1) and apply what is different (`manifest.diff`): add the areas it names for the first time,
    change the ones it says something new about, retire the ones it no longer names, and bring back one it dropped
    before. A field a person changed here, an area a person added and one a person retired are left alone."""
    parsed = mf.parse(raw)
    if parsed.product != product.slug:
        raise mf.ManifestError(f"this manifest is for {parsed.product!r}, not {product.slug!r}")
    areas = list(ProductArea.objects.select_for_update().filter(product=product))
    got = mf.diff(areas, parsed, dropped=_dropped(product))
    by_key = {a.key: a for a in areas}
    now = timezone.now()

    def write(area: ProductArea, want: mf.AreaSpec, action: str, why: str) -> None:
        before = state_of(area)
        for f in mf.FIELDS:
            setattr(area, f, getattr(want, f))
        area.status, area.decided_by, area.decided_at = ProductArea.CONFIRMED, actor.user, now
        area.save()
        _log(product, area.key, action, actor, via=f"{via}:{why}", before=before, after=state_of(area))

    for spec in got.new:
        area = ProductArea.objects.create(product=product, key=spec.key, **spec.said(),
                                          provenance=ProductArea.MANIFEST,
                                          evidence=[f"code:{c}" for c in spec.matchers.get("code", [])][:20],
                                          proposed_by=actor.user, decided_by=actor.user, decided_at=now)
        _log(product, spec.key, AreaChange.CREATED, actor, via=f"{via}:new", after=state_of(area))
    for _held, want in got.changed:
        write(by_key[want.key], want, AreaChange.EDITED, "changed")
    for spec in got.back:
        write(by_key[spec.key], spec, AreaChange.RESTORED, "back")
    for spec in got.gone:
        area = by_key[spec.key]
        before = state_of(area)
        area.status, area.decided_by, area.decided_at = ProductArea.RETIRED, actor.user, now
        area.save()
        _log(product, spec.key, AreaChange.RETIRED, actor, via=f"{via}:gone", before=before, after=state_of(area))
    # What it says now, whatever stands here, is what the next import is compared with.
    said = {spec.key: spec.said() for spec in parsed.areas}
    for area in ProductArea.objects.filter(product=product, key__in=said):
        if area.manifest != said[area.key]:
            area.manifest = said[area.key]
            area.save(update_fields=["manifest"])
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
