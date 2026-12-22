"""/api/harness: the runner's half of a plain model call (`model_calls.py`)."""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja.errors import HttpError

from apps.api.route_gates import gate

from . import model_calls
from .api import router, runner_or_404  # noqa: E402
from .models import Runner
from .runner_protocol import acting_runner_q
from .schemas.model_calls import ModelCallOut, ModelCallPartIn, ModelCallPartOut


def _acting_runner_or_404(request: HttpRequest, runner_id: uuid.UUID) -> Runner:
    """The box itself, not a person who can see it: the request and its answer are a site's."""
    runner = runner_or_404(request, runner_id)
    if not Runner.objects.filter(acting_runner_q(request.user), pk=runner.pk).exists():
        raise HttpError(404, "runner not found")
    return runner


@router.post("/runners/{runner_id}/model-calls/{call_id}/take", response=ModelCallOut)
@gate("runner", kind="action")
def take_model_call(request: HttpRequest, runner_id: uuid.UUID, call_id: uuid.UUID):
    """Take a model call this runner was offered. 404 once another runner has it, or it is over."""
    got = model_calls.take(_acting_runner_or_404(request, runner_id), call_id)
    if got is None:
        raise HttpError(404, "no such call to take")
    return got


@router.post("/runners/{runner_id}/model-calls/{call_id}/parts", response=ModelCallPartOut)
@gate("runner", kind="action")
def post_model_call_part(request: HttpRequest, runner_id: uuid.UUID, call_id: uuid.UUID, payload: ModelCallPartIn):
    """The next part of the answer to a call this runner took. Relayed, never stored."""
    runner = _acting_runner_or_404(request, runner_id)
    return {"listening": model_calls.pass_on(
        runner, call_id, seq=payload.seq, events=payload.events, done=payload.done,
        error=payload.error.model_dump() if payload.error else None)}
