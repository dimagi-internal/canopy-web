"""Products and their areas: what canopy's people build, owned by one workspace, divided into the parts a user would
recognise, each with its weekly numbers. `docs/architecture/products.md`.

  Product      a product (`canopy`, `connect-labs`, …), owned by ONE workspace: that workspace's owners and admins (and
               an ancestor's) shape its areas, its members see them.
  ProductArea  one area of it, with what grounds it (matchers: code, docs, routes, MCP tools, events, agents), where it
               came from (a manifest, usage, a person), whether it is a feature or a foundation others stand on
               (`kind`), and its status: confirmed (live), or retired when it is gone.
  AreaChange   the append-only log of every change to an area: who or what made it, before and after.
  ProductKey   a product's own credential (`cprk_`), for one that is not a host site (`Product.site`): it speaks for
               the PRODUCT, not a person, and reaches only `/api/product/v1/` (that product's in/out API: report usage
               and errors, send its manifest, read its areas and numbers back). Minted and revoked by the product workspace's owners and admins; only its hash is kept.
  AreaWeek     one number of one area for one week: a metric from a closed list, a non-negative int, and where it came
               from (canopy counting itself, or the product reporting). Counts only: nothing here can hold an id, an
               email or a sentence (`vocabulary`). `actor` splits a total between people and agents, where known.
  ProductProblem  one kind of error the product has (or its silence), however often: where in the code, how often, first
               and last seen, its latest code path, and whether it is open, fixed or ignored (`problems.py`). Never what
               an error said, or whose it was.
  ErrorFeed    whether the product is telling canopy about its errors at all: its last report, its release.
  AreaReport   the record of a week being counted: when, whether the week was over, how each number was counted and
               from which list of areas. What tells a real change from a half-finished week or a new way of counting.
"""
from __future__ import annotations

import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.common.token_hash import hash_token

from . import vocabulary as v


class Product(models.Model):
    slug = models.CharField(max_length=64, unique=True)
    #: What its owners call it. A manifest never renames it.
    name = models.CharField(max_length=100)
    #: canopy-web itself (`Product.own`): it counts its own use and hands its own errors in, so there is nothing to
    #: connect. At most one; every other product connects through the product API.
    built_in = models.BooleanField(default=False, db_default=False, editable=False)
    #: The workspace that owns it: its owners and admins (and an ancestor's) shape its areas; its members see them.
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="products")
    #: The repositories it is built in (short names: `canopy-web`).
    repos = models.JSONField(default=list, blank=True)
    description = models.TextField(blank=True, default="")
    #: The sha256 of the last manifest imported, so the same manifest is not proposed again.
    manifest_sha = models.CharField(max_length=64, blank=True, default="")
    #: The host site it speaks as (Settings › Host sites): a request that site signs with its own key may report
    #: for this product (`product_auth`). A site of the same workspace, linked by its owners or admins; none = a product
    #: key, or it does not report.
    site = models.ForeignKey("tokens.AppCredential", null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="products")
    #: When it last sent canopy anything through the product API (numbers, areas, errors), and how it proved itself
    #: (`site`, `key`).
    last_report_at = models.DateTimeField(null=True, blank=True)
    last_report_via = models.CharField(max_length=8, blank=True, default="")
    #: The agent that looks at its problems (`problem_work.responder`); null = the fleet's debugger agent, where that is
    #: in the product's organisation.
    responder = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    #: The project it is run from: what Brain finds must be fixed in this product is on that project's list
    #: (`brain.places`). Of the product's own workspace; null = its findings stay with whoever they are about.
    project = models.ForeignKey("agents.AgentProject", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="products")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["slug"]
        constraints = [models.UniqueConstraint(fields=["built_in"], condition=models.Q(built_in=True),
                                               name="product_one_built_in")]

    def __str__(self) -> str:
        return self.slug

    def save(self, *args, **kwargs):
        if not v.is_key(self.slug):
            raise ValidationError(f"product slug {self.slug!r} is not kebab-case")
        super().save(*args, **kwargs)

    @classmethod
    def own(cls) -> Product | None:
        """canopy-web itself; None where this canopy does not track itself (a fresh or test database)."""
        return cls.objects.filter(built_in=True).first()


class ProductArea(models.Model):
    CONFIRMED, RETIRED = "confirmed", "retired"
    STATUSES = [(CONFIRMED, "Confirmed"), (RETIRED, "Retired")]
    KINDS = [(v.FEATURE, "Feature"), (v.FOUNDATION, "Foundation")]
    MANIFEST, USAGE, PERSON = "manifest", "usage", "person"
    PROVENANCES = [(MANIFEST, "Manifest"), (USAGE, "Usage"), (PERSON, "Person")]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="areas")
    key = models.CharField(max_length=64)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=12, choices=STATUSES, default=CONFIRMED)
    #: A feature people choose to use, or a foundation the others stand on (sign-in, agent access): a foundation is
    #: judged by whether it works, never by how much it is used.
    kind = models.CharField(max_length=12, choices=KINDS, default=v.FEATURE)
    #: What grounds it: {code, docs, routes, mcp_tools, events, agents: [str]} (`vocabulary.check_matchers`).
    matchers = models.JSONField(default=dict, blank=True)
    provenance = models.CharField(max_length=12, choices=PROVENANCES, default=PERSON)
    #: What it rests on: references (`code:<path>`, `doc:<path>`, `finding:<id>`, `week:<date>`), never words.
    evidence = models.JSONField(default=list, blank=True)
    #: What the product's manifest last said of it ({name, description, kind, matchers}); null when it never named it.
    #: Where the area differs from this, a person changed it, and their word stands (`services.import_manifest`).
    manifest = models.JSONField(null=True, blank=True)
    #: Who added it, and who last changed it and when; null when canopy did (its own manifest) or the product.
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+", db_column="proposed_by_id")
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+", db_column="decided_by_id")
    changed_at = models.DateTimeField(null=True, blank=True, db_column="decided_at")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["product", "key"]
        constraints = [models.UniqueConstraint(fields=["product", "key"], name="product_area_one_key")]

    def __str__(self) -> str:
        return f"{self.product_id}/{self.key}"

    def save(self, *args, **kwargs):
        if not v.is_key(self.key):
            raise ValidationError(f"area key {self.key!r} is not kebab-case")
        super().save(*args, **kwargs)


class AreaChange(models.Model):
    """One change to an area, never edited or deleted: what it was, what it became, and who or what changed it."""

    CREATED, EDITED, RETIRED, RESTORED = "created", "edited", "retired", "restored"
    #: `proposed`, `confirmed` and `rejected` are only in old rows: a change takes effect at once.
    ACTIONS = [(a, a) for a in (CREATED, EDITED, RETIRED, RESTORED, "proposed", "confirmed", "rejected")]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="area_changes")
    area_key = models.CharField(max_length=64)
    action = models.CharField(max_length=12, choices=ACTIONS)
    #: Why: `create`, `edit`, `retire`, or for a manifest `<import|product>:<new|changed|gone|back>`.
    via = models.CharField(max_length=24, blank=True, default="")
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                           related_name="+")
    #: The agent that acted, when one did (for its accountable person, `by_for`).
    agent_slug = models.CharField(max_length=64, blank=True, default="")
    by_for = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at", "-pk"]
        indexes = [models.Index(fields=["product", "-at"], name="area_change_by_product")]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError("an area change is never edited")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("an area change is never deleted")


class AreaWeek(models.Model):
    """One metric of one area for one week (its Monday, UTC). Counts only."""

    CANOPY, PRODUCT = "canopy", "product"
    SOURCES = [(CANOPY, "Canopy"), (PRODUCT, "Product")]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="weeks")
    area_key = models.CharField(max_length=64)
    week_start = models.DateField()
    metric = models.CharField(max_length=16, choices=[(m, m) for m in v.METRICS])
    #: For `error_class` the class name (`vocabulary.is_error_class`), for an item's count (`vocabulary.ITEM_METRICS`)
    #: the item's key (`vocabulary.is_item_key`); "" otherwise.
    dim = models.CharField(max_length=100, blank=True, default="")
    #: "" the area's total; `person` or `agent` the part of it that is theirs (`vocabulary.ACTORS`), where reported.
    actor = models.CharField(max_length=8, blank=True, default="", db_default="")
    value = models.PositiveBigIntegerField()
    source = models.CharField(max_length=8, choices=SOURCES)
    received_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["product", "week_start", "area_key", "metric"]
        constraints = [
            models.UniqueConstraint(fields=["product", "area_key", "week_start", "metric", "dim", "actor", "source"],
                                    name="area_week_one_value"),
            models.CheckConstraint(condition=models.Q(metric__in=list(v.METRICS)), name="area_week_closed_metric"),
            models.CheckConstraint(condition=models.Q(source__in=["canopy", "product"]), name="area_week_source"),
            models.CheckConstraint(condition=models.Q(metric__in=list(v.DIM_METRICS)) | models.Q(dim=""),
                                   name="area_week_dim_only_where_named"),
            models.CheckConstraint(condition=models.Q(actor="") | models.Q(actor__in=list(v.ACTORS),
                                                                           metric__in=list(v.SPLIT_METRICS)),
                                   name="area_week_actor"),
        ]
        indexes = [models.Index(fields=["product", "week_start"], name="area_week_by_week")]

    def save(self, *args, **kwargs):
        check_week(self.area_key, self.week_start, self.metric, self.dim, self.value, self.actor)
        super().save(*args, **kwargs)


def check_week(area_key, week_start, metric, dim, value, actor="") -> None:
    """ValidationError unless this is a storable area week: the one check every writer and `AreaWeek.save` ask."""
    if not v.is_area_key(area_key):
        raise ValidationError(f"area key {str(area_key)[:70]!r} is not kebab-case")
    if not v.is_monday(week_start):
        raise ValidationError("week_start is a Monday")
    if metric not in v.METRICS:
        raise ValidationError(f"metric is one of {', '.join(v.METRICS)}")
    if metric == v.ERROR_CLASS_METRIC:
        if not v.is_error_class(dim):
            raise ValidationError(f"{str(dim)[:70]!r} is not a class name")
    elif metric in v.ITEM_METRICS:
        if not v.is_item_key(dim):
            raise ValidationError(f"{str(dim)[:70]!r} is not an item's key")
    elif dim:
        raise ValidationError("only error_class and an item's counts carry a name")
    if actor and (actor not in v.ACTORS or metric not in v.SPLIT_METRICS):
        raise ValidationError(f"only {', '.join(v.SPLIT_METRICS)} are split, between {' and '.join(v.ACTORS)}")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= v.MAX_VALUE:
        raise ValidationError("a value is a non-negative int")


class AreaReport(models.Model):
    """One count of a product's week. The newest of a (product, week, source) describes the numbers held (`AreaWeek`).

    A week that is over keeps every different report of it, so a change made by re-sending it can be seen; the same
    report again only moves `received_at`. A week still under way is provisional: its next report takes its place."""

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="reports")
    week_start = models.DateField()
    source = models.CharField(max_length=8, choices=AreaWeek.SOURCES)
    #: How the product proved itself (`site`, `key`), or "" (canopy's own count, or a manager storing it).
    via = models.CharField(max_length=8, blank=True, default="")
    #: When the numbers were counted, and when canopy last received them.
    counted_at = models.DateTimeField()
    received_at = models.DateTimeField()
    #: Whether the week was over when it was counted, and the product did not say otherwise.
    complete = models.BooleanField()
    #: Where the product counted from (`audit_trail`, `umami`).
    counted_from = models.JSONField(default=list, blank=True)
    #: {metric: {"version": int, "means": str}}: what it says each number counts. A new version is a new way of
    #: counting, so numbers either side of it are not compared. A metric it says nothing about has version 0.
    definitions = models.JSONField(default=dict, blank=True)
    #: The list of areas it counted with: its manifest's sha256, the product's own word or the one canopy last imported.
    areas_version = models.CharField(max_length=64, blank=True, default="")
    areas = models.PositiveIntegerField()
    #: The sha256 of the numbers and everything said about them.
    digest = models.CharField(max_length=64)

    class Meta:
        ordering = ["-pk"]
        indexes = [models.Index(fields=["product", "week_start", "source"], name="area_report_by_week")]

    def version(self, metric: str) -> int:
        return int((self.definitions.get(metric) or {}).get("version") or 0)


class ErrorFeed(models.Model):
    """Whether a product is telling canopy about its errors. None = it never has. A test error only moves
    `last_test_at`: trying the connection from a laptop is not the product running."""

    product = models.OneToOneField(Product, on_delete=models.CASCADE, related_name="error_feed")
    first_report_at = models.DateTimeField(null=True, blank=True)
    last_report_at = models.DateTimeField(null=True, blank=True)
    last_test_at = models.DateTimeField(null=True, blank=True)
    #: The release the latest report came from, as the product names it.
    release = models.CharField(max_length=64, blank=True, default="")
    #: {release: when it was first heard from}, the newest `problems.RECENT_RELEASES`: what tells a release that may
    #: hold a fix from one that was already running when the fix was made.
    releases = models.JSONField(default=dict, blank=True, db_default={})
    #: The ids of the latest reports, so one sent again is counted once.
    recent_reports = models.JSONField(default=list, blank=True)
    #: The days (UTC) it stopped reporting for part of, back to `problems.DAYS_KEPT`: a count of errors on one of them
    #: is not the whole day's.
    quiet_days = models.JSONField(default=list, blank=True)
    #: {source: when it last reported}, for the parts (`web`, `worker`) that have said which they are.
    parts = models.JSONField(default=dict, blank=True, db_default={})
    #: When it last came back from having stopped: its parts are given time from then to be heard from.
    resumed_at = models.DateTimeField(null=True, blank=True)


class ProductProblem(models.Model):
    """One problem of a product: one row however often it happens, and no row per time it did."""

    ERROR, SILENCE = "error", "silence"
    KINDS = [(ERROR, "Error"), (SILENCE, "Stopped reporting")]
    OPEN, FIXED, IGNORED = "open", "fixed", "ignored"
    STATUSES = [(OPEN, "Open"), (FIXED, "Fixed"), (IGNORED, "Ignored")]
    NEW, RETURNED, JUMPED = "new", "returned", "jumped"
    WHYS = [(NEW, "New"), (RETURNED, "Came back after it was fixed"), (JUMPED, "Far more than usual")]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="problems")
    kind = models.CharField(max_length=8, choices=KINDS, default=ERROR)
    #: The part of the product it last happened in (`canopy_sdk.errors.SOURCES`), or that stopped; "" = not said, or
    #: all of it.
    source = models.CharField(max_length=12, blank=True, default="", db_default="")
    #: What makes it one problem: the class and the product's own file and function it happened in.
    fingerprint = models.CharField(max_length=64)
    type = models.CharField(max_length=150, blank=True, default="")
    file = models.CharField(max_length=200, blank=True, default="")
    function = models.CharField(max_length=150, blank=True, default="")
    line = models.PositiveIntegerField(default=0)
    #: The product area it is in: what the product said, else the area whose `code` claims the file; "" when none does.
    area_key = models.CharField(max_length=64, blank=True, default="")
    #: The code path of its latest time, outermost first: [{file, function, line}].
    frames = models.JSONField(default=list, blank=True)
    request_id = models.CharField(max_length=100, blank=True, default="")
    count = models.PositiveBigIntegerField(default=0)
    #: {day (UTC): how often}, the last `problems.DAYS_KEPT` days: its trend, and what "more than usual" is judged by.
    days = models.JSONField(default=dict, blank=True)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    first_release = models.CharField(max_length=64, blank=True, default="")
    last_release = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=8, choices=STATUSES, default=OPEN)
    why = models.CharField(max_length=8, choices=WHYS, default=NEW)
    #: How many times it came back after being fixed.
    returns = models.PositiveIntegerField(default=0)
    #: When it was last marked fixed or ignored, by whom (null = canopy or an agent's login gone) and in what words.
    decided_at = models.DateTimeField(null=True, blank=True)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    decided_note = models.TextField(blank=True, default="")
    #: The release running when it was fixed in code not live yet: until a newer one runs, the error is only counted
    #: (`problems.RELEASE_WAIT` at most). "" = fixed there and then.
    fixed_after_release = models.CharField(max_length=64, blank=True, default="")
    #: The investigation canopy gave its agent, whose alert says who has it.
    investigation = models.OneToOneField("harness.FailureInvestigation", null=True, blank=True,
                                         on_delete=models.SET_NULL, related_name="product_problem")

    class Meta:
        ordering = ["-last_seen_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["product", "fingerprint"], name="product_problem_one_row")]
        indexes = [models.Index(fields=["product", "status", "-last_seen_at"], name="product_problem_open")]

    def __str__(self) -> str:
        return f"{self.product_id}/{self.pk} {self.type or self.kind} {self.status}"


class ProductKey(models.Model):
    """The product's own credential for canopy's product API (`/api/product/v1/`): it reports that product's usage,
    sends its manifest and reads its own areas and numbers back, and nothing else. No canopy user, ever: it can
    confirm nothing and read nothing of anyone's. Only the sha256 of the raw key is stored; the raw value is shown
    once, when minted."""

    PREFIX = "cprk_"

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="keys")
    label = models.CharField(max_length=100, blank=True, default="")
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self) -> str:
        return f"{self.product_id} key {self.pk}"

    @classmethod
    def mint(cls, product: Product, *, by=None, label: str = "") -> tuple[ProductKey, str]:
        raw = cls.PREFIX + secrets.token_urlsafe(32)
        key = cls.objects.create(product=product, label=(label or "")[:100], token_hash=hash_token(raw),
                                 created_by=by)
        return key, raw

    @classmethod
    def lookup(cls, raw: str) -> ProductKey | None:
        """A live (unrevoked) key by its raw value, or None."""
        if not raw or not raw.startswith(cls.PREFIX):
            return None
        return (cls.objects.select_related("product", "product__workspace")
                .filter(token_hash=hash_token(raw), revoked_at__isnull=True).first())
