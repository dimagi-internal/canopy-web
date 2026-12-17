"""The labs AWS bill's trend (`/api/aws-billing`), for canopy superusers.

canopy-web reads nothing from AWS: the numbers are Ada's `bin/ada-aws-spend --json`,
uploaded by Ada (`--upload`) or by a superuser from `/aws-billing`. The bill is one AWS
account shared by every app, so it spans every workspace: superusers only, like `/aws-keys`.
"""
from __future__ import annotations

from django.conf import settings
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate

from . import services
from .schemas import AwsBillingReportIn, AwsBillingTrendOut, AwsBillingUploadResultOut

router = Router(auth=session_auth, tags=["aws"])


def _is_superuser(user) -> bool:
    return bool(getattr(user, "is_superuser", False) and getattr(user, "is_active", False))


def _may_upload(user) -> bool:
    """A superuser, or a named fleet holder (`CANOPY_FLEET_HOLDERS`: Ada), who runs the report."""
    if _is_superuser(user):
        return True
    email = (getattr(user, "email", "") or "").strip().lower()
    holders = {e.strip().lower() for e in getattr(settings, "CANOPY_FLEET_HOLDERS", []) if e.strip()}
    return bool(email) and email in holders


@router.get("/aws-billing", response=AwsBillingTrendOut, summary="The labs AWS bill, month by month, per app")
@gate("superuser")
def get_aws_billing(request: HttpRequest, account: str | None = None) -> dict:
    """Every month uploaded for the account (the latest upload's by default), oldest first, with each
    app's direct cost and its estimated share of shared infra, plus the latest upload's inventory."""
    if not _is_superuser(request.user):
        raise HttpError(403, "the AWS bill is for a canopy superuser")
    return {**services.trend(account), "can_upload": True}


@router.post("/aws-billing/uploads", response=AwsBillingUploadResultOut,
             summary="Upload an `ada-aws-spend --json` report")
@gate("superuser", "fleet-holder", kind="telemetry")  # either: a superuser, or Ada (who runs the report)
def upload_aws_billing(request: HttpRequest, payload: AwsBillingReportIn) -> dict:
    """Keep the report and fold its months into the trend. A month already held is replaced only by a
    report generated the same day or later, and a complete month never by a month-to-date one."""
    if not _may_upload(request.user):
        raise HttpError(403, "uploading the AWS bill needs a canopy superuser or a named fleet holder")
    try:
        upload, written, skipped = services.ingest(payload.model_dump(), request.user)
    except services.ReportError as e:
        raise HttpError(422, str(e)) from None
    return {"id": upload.pk, "account": upload.account, "generated": upload.generated,
            "written": written, "skipped": skipped}
