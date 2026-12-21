"""Products and their areas: what canopy's people build, owned by one workspace, divided into the parts a user would
recognise, each with its weekly numbers. `docs/architecture/products.md`.

  Product      a product (`canopy`, `connect-labs`, …), owned by ONE workspace: that workspace's owners and admins (and
               an ancestor's) shape its areas, its members see them.
  ProductArea  one area of it, with what grounds it (matchers: code, docs, routes, MCP tools, events, agents), where it
               came from (a manifest, usage, a person) and its status: proposed until an owner confirms it, retired
               when it is gone (a retired key is never reused). An open change to a confirmed area waits in `pending`.
  AreaChange   the append-only log of every change to an area: who proposed, who decided, before and after.
  ProductKey   a product's own credential (`cprk_`), for one that is not a connected site (`Product.site`): it speaks for the PRODUCT, not a person, and reaches only
               `/api/product/v1/` (that product's in/out API: report usage, propose its manifest, read its areas and
               numbers back). Minted and revoked by the product workspace's owners and admins; only its hash is kept.
  AreaWeek     one number of one area for one week: a metric from a closed list, a non-negative int, and where it came
               from (canopy counting itself, or the product reporting). Counts only: nothing here can hold an id, an
               email or a sentence (`vocabulary`).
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
    name = models.CharField(max_length=100)
    #: The workspace that owns it: its owners and admins (and an ancestor's) shape its areas; its members see them.
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="products")
    #: The repositories it is built in (short names: `canopy-web`).
    repos = models.JSONField(default=list, blank=True)
    description = models.TextField(blank=True, default="")
    #: The sha256 of the last manifest imported, so the same manifest is not proposed again.
    manifest_sha = models.CharField(max_length=64, blank=True, default="")
    #: The connected site it speaks as (Settings › Host sites): a request that site signs with its own key may report
    #: for this product (`product_auth`). A site of the same workspace, linked by its owners or admins; none = a product
    #: key, or it does not report.
    site = models.ForeignKey("tokens.AppCredential", null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="products")
    #: When it last sent canopy something through the product API, and how it proved itself (`site`, `key`).
    last_report_at = models.DateTimeField(null=True, blank=True)
    last_report_via = models.CharField(max_length=8, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["slug"]

    def __str__(self) -> str:
        return self.slug

    def save(self, *args, **kwargs):
        if not v.is_key(self.slug):
            raise ValidationError(f"product slug {self.slug!r} is not kebab-case")
        super().save(*args, **kwargs)


class ProductArea(models.Model):
    PROPOSED, CONFIRMED, RETIRED = "proposed", "confirmed", "retired"
    STATUSES = [(PROPOSED, "Proposed"), (CONFIRMED, "Confirmed"), (RETIRED, "Retired")]
    MANIFEST, USAGE, PERSON = "manifest", "usage", "person"
    PROVENANCES = [(MANIFEST, "Manifest"), (USAGE, "Usage"), (PERSON, "Person")]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="areas")
    key = models.CharField(max_length=64)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=12, choices=STATUSES, default=PROPOSED)
    #: What grounds it: {code, docs, routes, mcp_tools, events, agents: [str]} (`vocabulary.check_matchers`).
    matchers = models.JSONField(default=dict, blank=True)
    provenance = models.CharField(max_length=12, choices=PROVENANCES, default=PERSON)
    #: What it rests on: references (`code:<path>`, `doc:<path>`, `finding:<id>`, `week:<date>`), never words.
    evidence = models.JSONField(default=list, blank=True)
    #: A change proposed to it and not yet decided: {name, description, matchers, retire, provenance}.
    pending = models.JSONField(null=True, blank=True)
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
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
    """One change to an area, never edited or deleted: the record of who proposed and who decided."""

    PROPOSED, CREATED, EDITED, CONFIRMED, REJECTED, RETIRED = (
        "proposed", "created", "edited", "confirmed", "rejected", "retired")
    ACTIONS = [(a, a) for a in (PROPOSED, CREATED, EDITED, CONFIRMED, REJECTED, RETIRED)]

    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="area_changes")
    area_key = models.CharField(max_length=64)
    action = models.CharField(max_length=12, choices=ACTIONS)
    #: Why: `import`, `edit`, `retire`, `decide`, …, and for an import the diff it came from (`new`, `changed`, `gone`).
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
    #: Only for `error_class`: the class name (`vocabulary.is_error_class`); "" otherwise.
    dim = models.CharField(max_length=100, blank=True, default="")
    value = models.PositiveBigIntegerField()
    source = models.CharField(max_length=8, choices=SOURCES)
    received_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["product", "week_start", "area_key", "metric"]
        constraints = [
            models.UniqueConstraint(fields=["product", "area_key", "week_start", "metric", "dim", "source"],
                                    name="area_week_one_value"),
            models.CheckConstraint(condition=models.Q(metric__in=list(v.METRICS)), name="area_week_closed_metric"),
            models.CheckConstraint(condition=models.Q(source__in=["canopy", "product"]), name="area_week_source"),
            models.CheckConstraint(condition=models.Q(metric="error_class") | models.Q(dim=""),
                                   name="area_week_dim_only_for_error_class"),
        ]
        indexes = [models.Index(fields=["product", "week_start"], name="area_week_by_week")]

    def save(self, *args, **kwargs):
        check_week(self.area_key, self.week_start, self.metric, self.dim, self.value)
        super().save(*args, **kwargs)


def check_week(area_key, week_start, metric, dim, value) -> None:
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
    elif dim:
        raise ValidationError("only error_class carries a class name")
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= v.MAX_VALUE:
        raise ValidationError("a value is a non-negative int")


class ProductKey(models.Model):
    """The product's own credential for canopy's product API (`/api/product/v1/`): it reports that product's usage,
    proposes its manifest and reads its own areas and numbers back, and nothing else. No canopy user, ever: it can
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
