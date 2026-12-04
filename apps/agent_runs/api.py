"""Django Ninja router for the unified agent run lifecycle, mounted under the
`/api/agents/{slug}/runs/...` namespace.

Store-agnostic by construction: every handler resolves the agent's `RunStore`
via `resolver.get_run_store` and then calls ONLY the `RunStore` Protocol. Which
store answers (DB-as-truth today, Drive-as-truth later) is the resolver's
concern, never an endpoint's. Responses are the storage-agnostic read model
(`Run` / `RunSummary` / `Step` / `Gate`) straight from `schemas.py` — the read
model stays the single source of truth.
"""
from __future__ import annotations

from typing import Literal

from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError
from pydantic import Field

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.pagination import Page, clamp_limit, paginate
from apps.api.route_gates import gate
from apps.common.schemas import StrictModel

from . import kinds, resolver
from .schemas import Gate, Run, RunMode, RunSummary, Step, StepStatus, Verdict, VerdictKind
from .stores import RunStore

router = Router(auth=session_auth, tags=["agent-runs"])


# ---- request input schemas (the read-model schemas in schemas.py stay pure
#      Out/read-model types; these are the write-side payloads) ----
class StepIn(StrictModel):
    """A seed step for a freshly created run."""

    key: str = Field(min_length=1, max_length=120)
    ordinal: int = 0
    title: str = ""
    status: StepStatus = "pending"


class RunCreateIn(StrictModel):
    """Create a run (optionally seeded with steps)."""

    label: str = ""
    mode: RunMode = "review"
    current_step: str = ""
    session_link: str = ""
    steps: list[StepIn] = Field(default_factory=list)


class GateDecisionIn(StrictModel):
    """Record (close) a gate decision on a step."""

    decision: str = Field(min_length=1, max_length=120)
    decided_by: str = ""
    note: str = ""


class VerdictIn(StrictModel):
    """Record a judge/QA verdict on a step. `kind=qa` is the binary gate;
    `kind=judge` carries the 0-N quality score that the run aggregates."""

    kind: VerdictKind
    score: float | None = None
    passed: bool | None = None
    criteria: dict = Field(default_factory=dict)
    rationale: str = ""


class RunForkIn(StrictModel):
    """Fork a run at a step boundary."""

    at_step: str = Field(min_length=1, max_length=120)
    # `FORK_MODES` (canopy_agent_runs).
    mode: Literal["keep-overrides-only", "keep-all"] = "keep-overrides-only"
    # {step_key: {question: <override-str-or-edit-dict>}} — see stores._apply_decision_edit
    edits: dict = Field(default_factory=dict)


# ---- helpers ----
def _store_for(request, slug: str, *, write: bool = False) -> tuple[object, RunStore]:
    """`write=True` is the reshaping tier (`AGENT_WORK`), or the agent itself
    under its own login: creating a run, recording a gate decision or a verdict,
    forking. They were membership-only, so a viewer could approve a run's gate."""
    from apps.agents.gates import agent_for_read, agent_for_work

    if write:
        agent = agent_for_work(request, slug, allow_own_login=True,
                               forbidden="changing an agent's runs requires the editor role or above")
    else:
        agent = agent_for_read(request, slug)
    return agent, resolver.get_run_store(agent)


def _run_id_or_404(slug: str, run_id: str) -> None:
    """A run id is the run's numeric primary key; anything else names no run (404),
    rather than reaching the database as a value it cannot compare."""
    if not (run_id.isascii() and run_id.isdecimal() and int(run_id) < 2**63):
        raise HttpError(404, f"run '{run_id}' not found for agent '{slug}'")


def _kind_gate(request, agent, run_id: str, *, write: bool = False, fork: bool = False) -> None:
    """A run of a kind another app governs (`kinds`) is read and written by that app's
    rule: 404 to a caller it does not let read the run, 403 to one it does not let
    write it, 409 for a fork (the copy would be a plain run every reader of the agent
    sees). A run of any other kind passes."""
    if not kinds.governed():
        return
    from .models import AgentRun  # noqa: PLC0415 — beside the one question it answers

    run = AgentRun.objects.filter(agent=agent, pk=run_id).first()
    if run is None or run.kind not in kinds.governed():
        return
    if not kinds.may_read(request, run):
        raise HttpError(404, f"run '{run_id}' not found for agent '{agent.slug}'")
    if fork:
        raise HttpError(409, f"a {run.kind} run is copied through its own route, not forked here")
    if write and not kinds.may_write(request, run):
        raise HttpError(403, f"changing this {run.kind} run is decided by its {run.kind}'s access")


def _hidden_run_ids(request, agent) -> set[str]:
    """The agent's runs whose kind's own rule does not let the caller read them."""
    if not kinds.governed():
        return set()
    from .models import AgentRun  # noqa: PLC0415 — beside the one question it answers

    return {str(pk) for pk in AgentRun.objects.filter(agent=agent).exclude(kinds.readable_q(request))
            .values_list("pk", flat=True)}


def _run_or_404(store: RunStore, slug: str, run_id: str) -> Run:
    try:
        return store.get_run(slug, run_id)
    except (ObjectDoesNotExist, KeyError):
        raise HttpError(404, f"run '{run_id}' not found for agent '{slug}'")


# ---- endpoints ----
@router.get("/{slug}/runs/", response=Page[RunSummary], summary="List an agent's runs",)
@gate("member")
def list_runs(request: HttpRequest, slug: str, limit: int = 100) -> Page[RunSummary]:
    limit = clamp_limit(limit)
    agent, store = _store_for(request, slug)
    hidden = _hidden_run_ids(request, agent)
    items = [r for r in store.list_runs(agent.slug) if r.id not in hidden]
    return paginate(items, offset=0, limit=limit)


@router.post("/{slug}/runs/", response={201: RunSummary, **refusals(422)}, summary="Create a run",)
@gate("agent.work", kind="content")
def create_run(request: HttpRequest, slug: str, payload: RunCreateIn) -> Status:
    """Each step's `key` names it within the run, so a key given twice is a 422."""
    agent, store = _store_for(request, slug, write=True)
    keys = [s.key for s in payload.steps]
    if len(set(keys)) != len(keys):
        raise HttpError(422, "each step's key names it within the run: a key is given twice")
    try:
        summary = store.create_run(
            agent.slug,
            label=payload.label,
            mode=payload.mode,
            current_step=payload.current_step,
            session_link=payload.session_link,
            steps=[s.model_dump() for s in payload.steps],
        )
    except NotImplementedError as exc:
        # Drive-backed agents don't create runs through this API (the resolver
        # seam). Surface as a clean 409 rather than a 500.
        raise HttpError(409, str(exc))
    return Status(201, summary)


@router.get("/{slug}/runs/{run_id}/", response=Run, summary="Full run read model",)
@gate("member")
def get_run(request: HttpRequest, slug: str, run_id: str) -> Run:
    agent, store = _store_for(request, slug)
    _run_id_or_404(slug, run_id)
    _kind_gate(request, agent, run_id)
    return _run_or_404(store, agent.slug, run_id)


@router.get("/{slug}/runs/{run_id}/steps/", response=list[Step], summary="A run's steps",)
@gate("member")
def list_steps(request: HttpRequest, slug: str, run_id: str) -> list[Step]:
    agent, store = _store_for(request, slug)
    _run_id_or_404(slug, run_id)
    _kind_gate(request, agent, run_id)
    _run_or_404(store, agent.slug, run_id)  # 404 if the run doesn't exist
    return store.list_steps(agent.slug, run_id)


@router.post("/{slug}/runs/{run_id}/steps/{step_key}/gate", response={201: Gate},
             summary="Record a gate decision on a step",)
@gate("agent.work", kind="content")
def record_gate(request: HttpRequest, slug: str, run_id: str, step_key: str,
                payload: GateDecisionIn) -> Status:
    agent, store = _store_for(request, slug, write=True)
    _run_id_or_404(slug, run_id)
    _kind_gate(request, agent, run_id, write=True)
    decided_by = payload.decided_by or getattr(request.user, "email", "")
    try:
        gate = store.record_gate(
            agent.slug, run_id, step_key,
            decision=payload.decision, decided_by=decided_by, note=payload.note,
        )
    except (ObjectDoesNotExist, KeyError):
        raise HttpError(404, f"step '{step_key}' not found in run '{run_id}'")
    return Status(201, gate)


@router.post("/{slug}/runs/{run_id}/steps/{step_key}/verdict", response={201: Verdict},
             summary="Record a judge/QA verdict on a step",)
@gate("agent.work", kind="content")
def record_verdict(request: HttpRequest, slug: str, run_id: str, step_key: str,
                   payload: VerdictIn) -> Status:
    agent, store = _store_for(request, slug, write=True)
    _run_id_or_404(slug, run_id)
    _kind_gate(request, agent, run_id, write=True)
    try:
        verdict = store.record_verdict(
            agent.slug, run_id, step_key,
            kind=payload.kind, score=payload.score, passed=payload.passed,
            criteria=payload.criteria, rationale=payload.rationale,
        )
    except (ObjectDoesNotExist, KeyError):
        raise HttpError(404, f"step '{step_key}' not found in run '{run_id}'")
    return Status(201, verdict)


@router.post("/{slug}/runs/{run_id}/fork", response={201: RunSummary}, summary="Fork a run",)
@gate("agent.work", kind="content")
def fork_run(request: HttpRequest, slug: str, run_id: str, payload: RunForkIn) -> Status:
    agent, store = _store_for(request, slug, write=True)
    _run_id_or_404(slug, run_id)
    _kind_gate(request, agent, run_id, fork=True)
    try:
        summary = store.fork(
            agent.slug, run_id, payload.at_step,
            mode=payload.mode, edits=payload.edits,
        )
    except (ObjectDoesNotExist, KeyError):
        raise HttpError(404, f"run '{run_id}' not found for agent '{slug}'")
    except ValueError as exc:
        raise HttpError(400, str(exc))
    return Status(201, summary)
