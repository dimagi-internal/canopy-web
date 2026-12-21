"""Products and areas over the API. Requests forbid unknown fields (`StrictModel`), so a usage report that carries an
identifying field (a user id, an email, a name) is refused whole, never stored without it."""
from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import Field

from apps.common.schemas import StrictModel

from . import vocabulary as v

Matchers = dict[str, list[str]]


class AreaPendingOut(StrictModel):
    # The change proposed and not yet decided: new words and matchers, or retiring the area.
    name: str | None = None
    description: str | None = None
    matchers: Matchers | None = None
    retire: bool = False
    provenance: str = ""


class ProductAreaOut(StrictModel):
    key: str
    name: str
    description: str
    status: Literal["proposed", "confirmed", "retired"]
    matchers: Matchers
    provenance: Literal["manifest", "usage", "person"]
    # References (code:<path>, doc:<path>, finding:<id>), never words.
    evidence: list[str]
    pending: AreaPendingOut | None = None
    # Who proposed it and who decided it last, by name, for the product's members; "" when canopy did (its own manifest).
    proposed_by: str = ""
    decided_by: str = ""
    decided_at: dt.datetime | None = None
    # The knowledge-graph entity a finding names to say it is about this area.
    entity: str


class ProductOut(StrictModel):
    slug: str
    name: str
    workspace: str
    repos: list[str]
    description: str
    # Whether the caller may change its areas and decide its proposals (an owner or admin of its workspace, or above).
    may_manage: bool
    areas: list[ProductAreaOut]
    # Areas with something proposed for an owner to decide.
    proposals: int


class ProductIn(StrictModel):
    workspace: str = Field(max_length=64, description="The workspace that owns it: you manage learning there.")
    slug: str = Field(max_length=64, description="Kebab-case, unique across canopy, and never changed.")
    name: str = Field(max_length=100)
    description: str = Field("", max_length=500)
    repos: list[str] = Field(default_factory=list, max_length=20, description="Its repositories, if you want them named.")
    site: str = Field("", max_length=100, description="The connected site it reports as (Settings › Host sites), by "
                                                      "name; empty for none.")


class ProductPatchIn(StrictModel):
    name: str | None = Field(None, max_length=100)
    description: str | None = Field(None, max_length=500)
    repos: list[str] | None = Field(None, max_length=20)
    site: str | None = Field(None, max_length=100, description="A connected site of the product's workspace, by name; "
                                                               "\"\" unlinks it.")


class ProductConnectionOut(StrictModel):
    """How the product reports to canopy, for the people who manage it."""

    product: str
    # The connected site whose signed requests speak for it; "" when none is linked.
    site: str
    # The workspace's connected sites, by name: what `site` may be set to.
    sites: list[str]
    # Product keys in use (not revoked).
    keys: int
    last_report_at: dt.datetime | None
    # How the last report proved itself; "" when it never reported.
    last_report_via: Literal["", "site", "key"]


class ProductAreaIn(StrictModel):
    key: str = Field(description="Kebab-case, stable; a retired key is never reused.")
    name: str
    description: str = ""
    matchers: Matchers = Field(default_factory=dict,
                               description="Any of code, docs, routes, mcp_tools, events, agents: lists of globs, "
                                           "path prefixes or names.")
    evidence: list[str] = Field(default_factory=list,
                                description="References it rests on (code:<path>, doc:<path>, finding:<id>).")
    propose: bool = Field(False, description="Hold it as a proposal for an owner to confirm instead of confirming it.")
    provenance: Literal["usage", "person"] = "person"


class ProductAreaPatchIn(StrictModel):
    name: str | None = None
    description: str | None = None
    matchers: Matchers | None = None
    evidence: list[str] | None = None


class AreaDecideIn(StrictModel):
    decision: Literal["confirm", "reject"]


class AreaDecideOut(StrictModel):
    # The area after the decision; null when a rejected proposal for a new area removed it.
    area: ProductAreaOut | None


class ManifestImportIn(StrictModel):
    manifest: str | dict = Field(description="The product's `.canopy/product-areas.yaml` as YAML or JSON text, or "
                                             "the object it parses to.")


class ManifestDiffAreaOut(StrictModel):
    key: str
    name: str


class ManifestImportOut(StrictModel):
    product: str
    # Proposed: areas held as proposals, changes waiting on confirmed areas, areas the manifest no longer names.
    new: list[ManifestDiffAreaOut]
    changed: list[ManifestDiffAreaOut]
    gone: list[ManifestDiffAreaOut]
    unchanged: list[str]
    # Keys the manifest names that were retired: never reused, so not proposed.
    retired: list[str]


class AreaChangeOut(StrictModel):
    area_key: str
    action: str
    via: str
    by: str
    agent: str
    by_for: str
    before: dict | None
    after: dict | None
    at: dt.datetime


# ---- weekly area usage (CONTRACT §2) ----------------------------------------------------------------------------

class AreaMetricsIn(StrictModel):
    requests: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    actions: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    people: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    sessions: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    errors: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    # Exception or class names only (`PermissionDenied`), never messages.
    error_classes: dict[str, int] | None = None
    p95_ms: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    views: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    top_share_pct: int | None = Field(None, ge=0, le=100)


class AreaUsageAreaIn(StrictModel):
    key: str
    metrics: AreaMetricsIn


class UnmappedPrefixIn(StrictModel):
    prefix: str = Field(max_length=200, pattern=r"^/[A-Za-z0-9_./:{}*\-]*$")
    requests: int = Field(ge=0, le=v.MAX_VALUE)


class UnmappedIn(StrictModel):
    requests: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    # Read and checked, never stored: a product's prefixes are its own to look at.
    top_prefixes: list[UnmappedPrefixIn] = Field(default_factory=list, max_length=50)


class AreaUsageIn(StrictModel):
    product: str
    week_start: dt.date
    generated_at: dt.datetime | None = None
    source: list[str] = Field(default_factory=list, max_length=10,
                              description="Where the product counted from (audit_trail, umami): checked, not stored.")
    areas: list[AreaUsageAreaIn] = Field(max_length=200)
    unmapped: UnmappedIn | None = None


class AreaUsageStoredOut(StrictModel):
    product: str
    week_start: dt.date
    stored: int
    # Keys the report named that the product has no live area for: import its manifest, then post again.
    unknown: list[str]


class AreaWeekOut(StrictModel):
    week_start: dt.date
    metrics: dict[str, int]
    # Error class name -> count.
    error_classes: dict[str, int]


class AreaUsageOut(StrictModel):
    key: str
    name: str
    status: str
    weeks: list[AreaWeekOut]


class ProductUsageOut(StrictModel):
    product: str
    workspace: str
    weeks: list[dt.date]
    areas: list[AreaUsageOut]


class PageViewIn(StrictModel):
    route: str = Field(max_length=200, description="The page's route pattern (`/w/:workspace/brain`), never its URL.")
    workspace: str = Field(max_length=64)
    n: int = Field(1, ge=1, le=500)


class PageViewsIn(StrictModel):
    views: list[PageViewIn] = Field(max_length=50)


class PageViewsOut(StrictModel):
    recorded: int


# ---- the product's own API (`/api/product/v1/`, `product_auth`) and its keys -------------------------------------

class ProductKeyIn(StrictModel):
    label: str = Field("", max_length=100, description="Where the key lives (`labs prod secrets`): no secret here.")


class ProductKeyOut(StrictModel):
    id: int
    product: str
    label: str
    created_by: str
    created_at: dt.datetime
    last_used_at: dt.datetime | None
    revoked_at: dt.datetime | None


class ProductKeyMintedOut(ProductKeyOut):
    # Shown once, never again: store it in the product's own secrets.
    key: str


class ProductSelfAreaOut(StrictModel):
    key: str
    name: str
    description: str
    status: Literal["proposed", "confirmed", "retired"]
    matchers: Matchers
    # A change proposed and not yet decided by the product's owners.
    pending: bool


class ProductSelfOut(StrictModel):
    product: str
    name: str
    workspace: str
    areas: list[ProductSelfAreaOut]
