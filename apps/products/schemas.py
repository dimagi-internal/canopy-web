"""Products and areas over the API. Requests forbid unknown fields (`StrictModel`), so a usage report that carries an
identifying field (a user id, an email, a name) is refused whole, never stored without it."""
from __future__ import annotations

import datetime as dt
from typing import Literal

from canopy_sdk import errors as wire
from pydantic import ConfigDict, Field

from apps.common.schemas import StrictModel

from . import vocabulary as v

Matchers = dict[str, list[str]]
AreaKind = Literal["feature", "foundation"]


class ProductAreaOut(StrictModel):
    key: str
    name: str
    description: str
    # confirmed: live.
    status: Literal["confirmed", "retired"]
    # A feature people choose to use, or a foundation the others stand on, judged by whether it works.
    kind: AreaKind
    matchers: Matchers
    provenance: Literal["manifest", "usage", "person"]
    # References (code:<path>, doc:<path>, finding:<id>), never words.
    evidence: list[str]
    # Who added it and who changed it last, by name, for the product's members; "" when its manifest did.
    added_by: str = ""
    changed_by: str = ""
    changed_at: dt.datetime | None = None
    # The knowledge-graph entity a finding names to say it is about this area.
    entity: str


class ProductOut(StrictModel):
    slug: str
    name: str
    workspace: str
    repos: list[str]
    description: str
    # Whether the caller may change its areas (an owner or admin of its workspace, or above).
    may_manage: bool
    areas: list[ProductAreaOut]


class ProductIn(StrictModel):
    workspace: str = Field(max_length=64, description="The workspace that owns it: you manage learning there.")
    slug: str = Field(max_length=64, description="Kebab-case, unique across canopy, and never changed.")
    name: str = Field(max_length=100)
    description: str = Field("", max_length=500)
    repos: list[str] = Field(default_factory=list, max_length=20,
                             description="Its repositories, if you want them named. A public one as `owner/name` lets "
                                         "`since_release` find the release a commit went out in.")
    site: str = Field("", max_length=100, description="The host site it reports as (Settings › Host sites), by "
                                                      "name; empty for none.")


class ProductPatchIn(StrictModel):
    name: str | None = Field(None, max_length=100)
    description: str | None = Field(None, max_length=500)
    repos: list[str] | None = Field(None, max_length=20)
    site: str | None = Field(None, max_length=100, description="A host site of the product's workspace, by name; "
                                                               "\"\" unlinks it.")
    responder: str | None = Field(None, max_length=64, description="The agent its problems go to, by slug; \"\" is "
                                                                   "canopy's default.")
    owner: str | None = Field(None, max_length=254, description="Who is asked the questions of what Brain finds has to "
                              "change in it, by email: a member of its workspace. \"\" for nobody.")


class ProductConnectionOut(StrictModel):
    """How the product reports to canopy, for the people who manage it."""

    product: str
    # The host site whose signed requests speak for it; "" when none is linked.
    site: str
    # The workspace's host sites, by name: what `site` may be set to.
    sites: list[str]
    # Product keys in use (not revoked).
    keys: int
    last_report_at: dt.datetime | None
    # How the last report proved itself; "" when it never reported.
    # `built_in`: canopy itself, which counts its own use and errors and has nothing to connect.
    last_report_via: Literal["", "site", "key", "built_in"]
    built_in: bool


class ProductAreaIn(StrictModel):
    key: str = Field(description="Kebab-case, stable; a retired key is never reused.")
    name: str
    description: str = ""
    matchers: Matchers = Field(default_factory=dict,
                               description="Any of code, docs, routes, mcp_tools, events, agents: lists of globs, "
                                           "path prefixes or names.")
    evidence: list[str] = Field(default_factory=list,
                                description="References it rests on (code:<path>, doc:<path>, finding:<id>).")
    kind: AreaKind = Field("feature", description="feature, or foundation: what the others stand on (sign-in, agent "
                                                  "access), judged by whether it works.")
    provenance: Literal["usage", "person"] = "person"


class ProductAreaPatchIn(StrictModel):
    name: str | None = None
    description: str | None = None
    kind: AreaKind | None = None
    matchers: Matchers | None = None
    evidence: list[str] | None = None


class ManifestImportIn(StrictModel):
    manifest: str | dict = Field(description="The product's `.canopy/product-areas.yaml` as YAML or JSON text, or "
                                             "the object it parses to.")


class ManifestDiffAreaOut(StrictModel):
    key: str
    name: str


class ManifestImportOut(StrictModel):
    product: str
    # What it changed: areas added, changed, retired because it no longer names them, and brought back.
    new: list[ManifestDiffAreaOut]
    changed: list[ManifestDiffAreaOut]
    gone: list[ManifestDiffAreaOut]
    back: list[ManifestDiffAreaOut]
    unchanged: list[str]
    # Keys it names that a person retired: they stay retired.
    retired: list[str]
    # Keys where a person's own change stands over what it says.
    kept: list[str]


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


# ---- weekly area usage ----------------------------------------------------------------------------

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


class AreaPartIn(StrictModel):
    """One side's part of an area's totals."""

    requests: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    actions: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    people: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    sessions: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    errors: int | None = Field(None, ge=0, le=v.MAX_VALUE)
    views: int | None = Field(None, ge=0, le=v.MAX_VALUE)


class AreaSplitIn(StrictModel):
    person: AreaPartIn | None = Field(None, description="People using it themselves, through its own interface.")
    agent: AreaPartIn | None = Field(None, description="AI agents and other software calling it, ones working for a "
                                                       "person included.")


class AreaEntryIn(StrictModel):
    """One of the things people pick from in an area, and how many times. A count left out is not reported, never zero."""

    key: str = Field(max_length=v.KEY_MAX, description="The item's name in the product's own list, kebab-case, with at "
                                                       "most 4 digits: never an id, a person or anything someone typed.")
    opened: int | None = Field(None, ge=0, le=v.MAX_VALUE, description="Times it was opened.")
    stayed: int | None = Field(None, ge=0, le=v.MAX_VALUE,
                               description="Times someone was still there three minutes after opening it.")
    blocked: int | None = Field(None, ge=0, le=v.MAX_VALUE,
                                description="Times someone tried something there that is not allowed.")


class AreaUsageAreaIn(StrictModel):
    key: str
    metrics: AreaMetricsIn = Field(description="The area's totals: everyone and everything.")
    by_actor: AreaSplitIn | None = Field(None, description="How much of the totals was people and how much was agents, "
                                                           "for the metrics the product can tell apart.")
    items: list[AreaEntryIn] | None = Field(None, max_length=v.MOST_ITEMS, description=(
        "For an area that is a list people pick from: each item's own counts. Name every item, with its zeros: one left "
        "out is not reported, which is not the same as unused. At most 1000 in a whole report."))


class MetricDefinitionIn(StrictModel):
    version: int = Field(ge=1, le=10**6, description="Raise it when the way this number is counted changes: weeks "
                                                     "either side are then not compared.")
    means: str = Field(max_length=300, description="What it counts, in one line.")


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
    generated_at: dt.datetime | None = Field(None, description="When it was counted; now, when not given.")
    source: list[str] = Field(default_factory=list, max_length=10,
                              description="Where the product counted from (audit_trail, umami).")
    complete: bool | None = Field(None, description="False when the count is missing part of the week. A week not over "
                                                    "when it was counted is never complete.")
    definitions: dict[str, MetricDefinitionIn] = Field(
        default_factory=dict, max_length=20, description="What each metric counts in this product, by metric.")
    areas_version: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9._-]*$",
                               description="Which list of areas it counted with: the sha256 of its manifest.")
    areas: list[AreaUsageAreaIn] = Field(max_length=200)
    unmapped: UnmappedIn | None = None


class AreaUsageStoredOut(StrictModel):
    product: str
    week_start: dt.date
    stored: int
    # Keys the report named that the product has no live area for: import its manifest, then post again.
    unknown: list[str]
    # Whether canopy holds it as a whole week; null when nothing was stored.
    complete: bool | None = None


class AreaWeekOut(StrictModel):
    week_start: dt.date
    metrics: dict[str, int]
    # The parts of `metrics` that are people's (`person`) and agents' (`agent`), where the product tells them apart.
    by_actor: dict[str, dict[str, int]] = Field(default_factory=dict)
    # Error class name -> count.
    error_classes: dict[str, int]
    # Item key -> its counts (`opened`, `stayed` three minutes later, `blocked`): times, never people, so they add up. An
    # item or a count that is missing was not reported, which is not zero.
    items: dict[str, dict[str, int]] = Field(default_factory=dict)


class AreaUsageOut(StrictModel):
    key: str
    name: str
    status: str
    # A foundation is judged by whether it works (errors, speed), not by how much it is used; "" for what is no area.
    kind: Literal["feature", "foundation", ""]
    weeks: list[AreaWeekOut]


class AreaMetricOut(StrictModel):
    metric: str
    kind: Literal["sum", "distinct", "percentile", "share"]
    # Whether it may be added across areas or weeks: never a count of different people or sessions, a time or a share.
    adds_up: bool
    better: Literal["up", "down"]
    # What it counts, in the product's own words when it says.
    means: str
    # The product's version of that definition in its newest report; 0 when it does not say.
    version: int


class AreaReportOut(StrictModel):
    """How one week was counted."""

    week_start: dt.date
    # partial: counted before the week was over, or the product says part is missing. none: never counted, not zero.
    state: Literal["complete", "partial", "none"]
    # Who counted it; null with no record.
    source: Literal["canopy", "product"] | None = None
    counted_at: dt.datetime | None = None
    received_at: dt.datetime | None = None
    counted_from: list[str] = Field(default_factory=list)
    areas_version: str = ""
    # Metric -> the version of its definition that week: weeks whose versions differ were counted differently.
    versions: dict[str, int] = Field(default_factory=dict)


class ProductUsageOut(StrictModel):
    product: str
    workspace: str
    weeks: list[dt.date]
    areas: list[AreaUsageOut]
    metrics: list[AreaMetricOut]
    # One per week.
    reports: list[AreaReportOut]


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
    status: Literal["confirmed", "retired"]
    kind: AreaKind
    matchers: Matchers
    # Always false: a manifest takes effect at once. Kept because the contract's first readers ask for it.
    pending: bool


class ProductSelfOut(StrictModel):
    product: str
    name: str
    workspace: str
    areas: list[ProductSelfAreaOut]


class _AsSent(StrictModel):
    """A value is taken as it was sent or refused: "3" is not 3, and nothing is trimmed, as `check_report` has it."""

    model_config = ConfigDict(strict=True, str_strip_whitespace=False)


class ErrorFrame(_AsSent):
    """One step of a code path. The product's own files are relative to its root; code canopy cannot name is `other`."""

    file: str
    function: str
    line: int = Field(ge=0)


class ErrorProblemIn(_AsSent):
    """One kind of error, since the last report. These are the names and types of the fields; what each may hold, and how
    long, is `canopy_sdk.errors.check_report`'s to say, for every report however it arrives. No field can hold a
    sentence."""

    type: str = Field(description="The exception's class, dotted by its module.")
    file: str
    function: str
    line: int = Field(ge=0)
    count: int = Field(ge=1)
    first_at: str = Field(description="ISO 8601, with a time zone.")
    last_at: str
    area: str = Field("", description="The product area it is in, when the product knows.")
    request_id: str = ""
    frames: list[ErrorFrame] = Field(max_length=wire.MAX_FRAMES + 1,
                                     description="The latest time's code path, outermost first.")


class RunnerErrorReportIn(_AsSent):
    """What a runner says of its errors. Which product and what kind of process it is are not its to say."""

    report_id: str = Field(description="32 hex characters, new for each report and kept for a retry.")
    release: str = Field("", description="The release that had the errors; for a runner, the commit it was built from.")
    problems: list[ErrorProblemIn] = Field(max_length=wire.MAX_PROBLEMS)


class ErrorReportIn(RunnerErrorReportIn):
    product: str
    source: Literal["", "web", "worker", "installed"] = Field(
        "", description="What sent it: a process serving the site, one working in the background, or a copy installed "
                        "on somebody's own machine.")


class ErrorReportOut(StrictModel):
    product: str
    stored: int
    # It was the test error (`canopy_test_error`): noted, and no problem made.
    test: bool
    # This `report_id` was already counted.
    again: bool
    # New problems canopy had no room for: it holds as many open ones of this product as it keeps.
    not_kept: int


class ProblemAgentOut(StrictModel):
    slug: str
    name: str


class ProductProblemOut(StrictModel):
    id: int
    # `silence` is the product, or the part of it `source` names, having stopped reporting.
    kind: Literal["error", "silence"]
    # Where the latest one happened: the website, the background worker, a copy installed on somebody's machine, or ""
    # when the product did not say.
    source: Literal["", "web", "worker", "installed"]
    type: str
    file: str
    function: str
    line: int
    area: str
    frames: list[ErrorFrame]
    request_id: str
    count: int
    # {day (UTC): how often}, for the days it happened, up to 30 back.
    days: dict[str, int]
    first_seen_at: dt.datetime
    last_seen_at: dt.datetime
    first_release: str
    last_release: str
    status: Literal["open", "fixed", "ignored"]
    # Why it was opened: new, returned after a fix, or ignored and far more than usual.
    why: Literal["new", "returned", "jumped"]
    returns: int
    decided_at: dt.datetime | None
    decided_by: str
    decided_note: str
    # Fixed in code the product does not run yet: only counted until it runs a new release.
    waits_for_release: bool
    investigation: int | None
    # `failure-investigations`' status; "" with none.
    investigation_status: str
    # Who has it now, by name: its agent, or the person it was handed to (`with_person`, and what they are asked).
    held_by: str
    with_person: bool
    asked_for: str
    # With `since_release`: canopy had not seen it before that release. Null when none was asked about.
    new_since_release: bool | None = None


class ProductPartOut(StrictModel):
    source: Literal["web", "worker"]
    state: Literal["reporting", "stopped"]
    last_report_at: dt.datetime


class SinceReleaseOut(StrictModel):
    # The release asked about, in full (with `for_commit`, the first one that holds that commit), and when its first
    # report arrived. Every report after it, an empty one too, says it was still looking: compare `last_report_at`.
    release: str
    first_heard_at: dt.datetime
    # The commit asked with, when it was not a release itself but went out inside one; "" otherwise.
    for_commit: str = ""
    # It is what the product's site or worker runs now (with `for_commit`: what runs now holds that commit). False: it
    # was replaced, or only an installed copy has it, so a short list says little.
    running: bool
    # How many kinds of error happened since, and how many of them canopy had never seen before.
    seen: int
    new: int


class ProductProblemsOut(StrictModel):
    product: str
    name: str
    workspace: str
    may_manage: bool
    # Whether canopy hears from the product: `stopped` is not healthy, whatever the list holds.
    state: Literal["never", "reporting", "stopped"]
    # canopy itself, which reports from inside: there is nothing to connect.
    built_in: bool
    # The parts that say which they are. One can be `stopped` while the product is `reporting`: that is not healthy.
    parts: list[ProductPartOut]
    last_report_at: dt.datetime | None
    last_test_at: dt.datetime | None
    release: str
    # Who its problems go to; null when no agent of its organisation can take them.
    responder: ProblemAgentOut | None
    # A manager chose it, rather than canopy's default.
    responder_chosen: bool
    # Who is asked the questions of what Brain finds has to change in it, by email; "" when nobody is.
    owner: str = ""
    open: int
    fixed: int
    ignored: int
    # canopy keeps so many problems of one product, and none of these is fixed, so there is nothing to forget: a new kind
    # of error is not kept.
    full: bool
    # The days (UTC) of the last 30 it was silent for part of: a problem's count on one is not the whole day's.
    quiet_days: list[dt.date]
    # What `since_release` asked about; null without it.
    since: SinceReleaseOut | None = None
    # The latest of the `status` asked for, at most 200: `open`, `fixed` and `ignored` say how many there are. With
    # `since_release`, those that happened since, of any status, the new ones first.
    problems: list[ProductProblemOut]


class ProblemDecideIn(StrictModel):
    status: Literal["fixed", "ignored", "open"]
    next_release: bool = Field(False, description="With `fixed`: the fix is not live yet, so only count the error until "
                                                  "the product runs a new release.")
    note: str = Field("", max_length=2000)
