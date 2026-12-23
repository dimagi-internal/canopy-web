"""canopy's runners report their errors, as copies of canopy's own code on other machines (`canopy_sdk.errors`, source
`installed`): `POST /api/harness/runners/{runner_id}/errors`.

The client is the SDK's, the report is checked as anyone's (`problem_work.ingest`), and the credential is the one the
runner already speaks the runner protocol with, so there is no product key on anybody's laptop. What a runner cannot say
is which product or kind of process it is: this fills both in. Which runner sent it is not kept.

Mounted at `/harness` (`apps/api/api.py`) so the runner's own token reaches it, while the code stays here: harness never
imports products."""
from __future__ import annotations

import uuid

from canopy_sdk import errors as wire
from django.http import HttpRequest
from ninja import Router

from apps.api.errors import TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.common.rate_limit import over
from apps.harness.runner_queries import runner_or_404

from . import problem_work, problems
from .models import Product
from .schemas import ErrorReportOut, RunnerErrorReportIn

router = Router(tags=["products"])

#: Reports of one runner in an hour. It sends one every five minutes at most, and one more for a new kind of error.
MOST_AN_HOUR = 40


@router.post("/runners/{runner_id}/errors", response={200: ErrorReportOut, **refusals(404, 422, 429)},
             summary="A runner reports which kinds of error it had (never what they said)")
@gate("runner", kind="runner-protocol")
def post_runner_errors(request: HttpRequest, runner_id: uuid.UUID, payload: RunnerErrorReportIn) -> dict:
    """What `canopy_sdk.errors` counted on the runner's machine: per kind of error, its class, where in canopy's code,
    how often, and the code path. 404 also when this canopy is not one of its own products."""
    runner = runner_or_404(request, runner_id)
    if over(f"products:runner-errors:{runner.pk}", MOST_AN_HOUR, 3600):
        raise ProblemError(429, "Too many requests", detail=f"at most {MOST_AN_HOUR} error reports an hour")
    product = Product.own()
    if product is None:
        raise ProblemError(404, "Not found", detail="this canopy does not keep its own errors")
    expected, runs = runner.expected_code_sha(), payload.release or runner.code_sha
    report = {**payload.model_dump(exclude_unset=True), "product": product.slug, "source": wire.INSTALLED}
    try:
        got = problem_work.ingest(product, report, outdated=bool(expected and runs and runs != expected))
    except problems.ReportRefused as e:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION, detail=str(e)) from e
    return got.out(product.slug)
