"""/api/harness/runners/{id}/tasks — what a person answered when their own computer asked them about a task that waits
for it (`task_computers`). The computer reads what to ask in `/sync` (`sections.computer_tasks`).

Registered on the harness router (`api.router`), like api_runner_projects."""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja.errors import HttpError

from apps.api.route_gates import gate

from . import task_computers
from .api import router, runner_or_404
from .schemas import ComputerTaskAnswerIn, ComputerTaskAnswerOut

#: Published operationIds keep the harness label (an operationId is an MCP tool name).
OPERATION_LABEL = "harness"


@router.post("/runners/{runner_id}/tasks/{waiting_id}/answer", response=ComputerTaskAnswerOut,
             summary="The runner reports what its owner answered about a task waiting for this computer")
@gate("runner", kind="runner-protocol")
def answer_computer_task(request: HttpRequest, runner_id: uuid.UUID, waiting_id: uuid.UUID,
                         payload: ComputerTaskAnswerIn) -> ComputerTaskAnswerOut:
    """`start` starts the task's agent here, once; `later`, `no_answer` and `opened` ask again later. A start that may
    not happen answers `started: false` with the reason in `problem`, and is asked again later."""
    row = task_computers.answer(runner_or_404(request, runner_id), waiting_id, payload.answer)
    if row is None:
        raise HttpError(404, "no such task waits for this computer")
    return ComputerTaskAnswerOut(started=row.started_at is not None and row.ended_at is None, problem=row.problem)
