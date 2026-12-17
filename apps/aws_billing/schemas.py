import datetime as dt

from ninja import Schema
from pydantic import BaseModel, ConfigDict


class AwsBillingWindowIn(BaseModel):  # pydantic, not ninja's Schema: Schema drops extra fields
    #: "YYYY-MM", or "YYYY-MM (MTD)" for a month not yet over.
    month: str
    total: float
    #: {app: {"direct": $, "shared_est": $}}
    apps: dict[str, dict[str, float]] = {}
    #: {app: {pool: $}}
    by_pool: dict[str, dict[str, float]] = {}
    #: [[service, usage_type, $], ...]
    top_lines: list[list] = []

    model_config = ConfigDict(extra="allow")


class AwsBillingReportIn(BaseModel):
    """The output of Ada's `bin/ada-aws-spend --json`, as is. Fields beyond these (weights,
    running services, ECR repos, attribution findings) are kept and shown from the latest upload."""
    account: str
    #: ISO date the report was generated.
    generated: str
    windows: list[AwsBillingWindowIn]

    model_config = ConfigDict(extra="allow")


class AwsBillingUploadResultOut(Schema):
    id: int
    account: str
    generated: dt.date
    #: Months this upload now holds.
    written: list[str]
    #: Months it did not replace: a newer upload already holds them (or holds them complete).
    skipped: list[str]


class AwsBillingMonthOut(Schema):
    month: str
    partial: bool
    as_of: dt.date
    total: float
    apps: dict[str, dict[str, float]]
    by_pool: dict[str, dict[str, float]]
    top_lines: list[list]


class AwsBillingLatestOut(Schema):
    generated: dt.date
    uploaded_at: dt.datetime
    uploaded_by: str
    tag_key: str
    services: list[dict]
    repos: list[dict]
    untagged: list[dict]
    stopped: list[dict]
    rds: list[dict]


class AwsBillingUploadOut(Schema):
    id: int
    generated: dt.date
    uploaded_at: dt.datetime
    uploaded_by: str
    months: list[str]


class AwsBillingTrendOut(Schema):
    account: str
    #: The apps the months split into, in display order ("shared" last).
    apps: list[str]
    months: list[AwsBillingMonthOut]
    latest: AwsBillingLatestOut | None
    uploads: list[AwsBillingUploadOut]
    #: Whether the caller may upload (a superuser, or a named fleet holder: Ada).
    can_upload: bool
