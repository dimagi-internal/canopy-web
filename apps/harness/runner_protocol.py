"""The runner protocol's frames, read once for both channels.

A runner speaks to canopy over REST (`apps/harness/api_*.py`) and over its
WebSocket (`apps/realtime/consumers.py::RunnerConsumer`). Both channels read a
heartbeat and a turn finish through these functions, with the same Pydantic
schemas (`HeartbeatIn`, `TurnFinishIn`), so a field the REST route honours
cannot be dropped by the socket — a WS beat that ignored `degraded`/`note`
reset a degraded box to ONLINE every 20 seconds.

Who may act as a runner is here too (`acting_runner_q`): its owner, and nobody
when it has none.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from pydantic import ValidationError

from apps.common import log_every

from . import latency, memory_use, routing, services
from .models import Runner, Turn
from .schemas import HeartbeatIn, TurnFinishIn

logger = logging.getLogger(__name__)

#: The statuses a RUNNER may finish a turn with. `missed` is the scheduler's.
RUNNER_FINISH_STATUSES = (Turn.DONE, Turn.FAILED, Turn.CANCELLED)


class ProtocolError(Exception):
    """A frame the protocol refuses. `status` is the HTTP status the REST route
    answers with; the socket reports `detail` in its ack instead."""

    def __init__(self, status: int, title: str, detail: str = ""):
        super().__init__(detail or title)
        self.status, self.title, self.detail = status, title, detail


def owned_runner_q(user) -> Q:
    """Runners `user` OWNS. A runner nobody owns is owned by nobody — a NULL
    owner fails closed (never `| Q(owner__isnull=True)`)."""
    return Q(owner=user)


def acting_runner_q(user) -> Q:
    """Runners `user` may ACT AS over the control channel (heartbeat, claim,
    report a turn): its own fleet runners. A computer's key holder has no
    runner app, so no control channel."""
    return owned_runner_q(user) & ~Q(kind=Runner.COMPUTER)


# -- heartbeat ----------------------------------------------------------------
def parse_heartbeat_frame(frame: dict) -> HeartbeatIn:
    """A socket frame as a `HeartbeatIn`, field by field. A malformed field
    costs that field its report (it takes the schema default), never the beat:
    losing the beat would take the box offline and stop it claiming."""
    good = {}
    for name in HeartbeatIn.model_fields:
        if name not in frame:
            continue
        try:
            HeartbeatIn.model_validate({name: frame[name]})
        except ValidationError:
            if log_every.due(f"runner-beat:{name}"):
                logger.warning("runner beat field dropped: %s did not parse", name)
            continue
        good[name] = frame[name]
    return HeartbeatIn.model_validate(good)


def data_mode_trusted(runner: Runner, *, device_key: bool) -> bool:
    """Whether a beat's `data_mode` may stand. A sensitive-data box's report is half of
    what routing relies on (`runner_requirements.in_force`), and the other half is a
    declaration its own admin makes — so the report must come from something that
    admin cannot simply type: a cloud box (whose mode its stack sets, not a person)
    signed in as itself with its device key. A laptop's report, or any beat sent with
    a person's token, is not believed."""
    return bool(device_key) and runner.kind == Runner.CLOUD


def heartbeat(runner: Runner, payload: HeartbeatIn, *, device_key: bool = False) -> Runner:
    """Record one beat — THE call both channels make.

    `device_key`: this beat was signed in with the runner's OWN credential, a
    `RunnerAccessToken` its approved device key bought — not a person's token. A
    data mode is believed only from such a beat of a CLOUD runner
    (`data_mode_trusted`); from anything else it is recorded as none."""
    # A cloud box's host is its name (`set_runner_name` keeps them one string), so the
    # box's own `RUNNER_HOST` only fills a blank host; after that a person owns it and
    # the box's beat must not put the old name back. A laptop's host is a fact about
    # the machine (`user@machine`), so its beat still wins.
    if payload.host and payload.host != runner.host and (runner.kind != Runner.CLOUD or not runner.host):
        runner.host = payload.host
        runner.save(update_fields=["host"])
    if payload.platform in ("macos", "windows", "linux") and payload.platform != runner.platform:
        runner.platform = payload.platform
        runner.save(update_fields=["platform"])
    return services.heartbeat(
        runner,
        active_turn_ids=payload.active_turn_ids,
        degraded=payload.degraded,
        note=payload.note[:255],
        ready=payload.ready,
        ready_note=payload.ready_note[:200] if not payload.ready else "",
        code_branch=payload.code_branch,
        code_version=payload.code_version,
        code_sha=payload.code_sha,
        code_committed_at=payload.code_committed_at,
        projects=payload.projects,
        profiles=payload.profiles,
        envelope=payload.envelope,
        midturn=payload.midturn,
        pack_check=payload.pack_check,
        isolated=payload.isolated,
        stored_projects=payload.stored_projects,
        sync=payload.sync,
        clis=payload.clis,
        claude_model=payload.claude_model,
        data_mode=payload.data_mode if data_mode_trusted(runner, device_key=device_key) else "",
        data_mode_hash=(payload.data_mode_hash
                        if data_mode_trusted(runner, device_key=device_key) else ""),
        health=payload.health.model_dump() if payload.health is not None else None,
        mailboxes_readable=payload.mailboxes_readable,
        mailboxes_unreadable=payload.mailboxes_unreadable,
        agents_unprepared=payload.agents_unprepared,
    )


# -- finish -------------------------------------------------------------------
def parse_finish_frame(frame: dict) -> TurnFinishIn:
    try:
        return TurnFinishIn.model_validate(
            {k: v for k, v in frame.items() if k in TurnFinishIn.model_fields})
    except ValidationError as exc:
        raise ProtocolError(422, "Invalid finish", detail=str(exc)) from exc


def _record_latency(turn: Turn, raw) -> None:
    marks, facts = latency.runner_marks(raw)
    kind = getattr(getattr(turn, "claimed_by", None), "kind", "")
    if kind:
        facts["runner_kind"] = kind
    if marks or raw:
        latency.mark(turn, facts, **marks)


#: At most this many plugins are kept per turn; longer strings are cut.
LOADED_PLUGINS_MAX = 40


def _record_loaded_plugins(turn: Turn, raw) -> None:
    """Keep the plugin versions the runner says the turn loaded. First write wins: a
    re-sent finish, or a later report, never rewrites what the turn ran with."""
    if not isinstance(raw, dict) or not raw or turn.loaded_plugins:
        return
    clean: dict = {}
    for key, facts in list(raw.items())[:LOADED_PLUGINS_MAX]:
        if not isinstance(key, str) or not key or not isinstance(facts, dict):
            continue
        clean[key[:120]] = {"version": str(facts.get("version") or "")[:40],
                            "sha": str(facts.get("sha") or "")[:40]}
    if not clean:
        return
    if Turn.objects.filter(pk=turn.pk, loaded_plugins={}).update(loaded_plugins=clean):
        turn.loaded_plugins = clean


def _claim_of(payload: TurnFinishIn) -> dict:
    return {"claimed_at": payload.claimed_at} if payload.claimed_at is not None else {}


def _refuse_other_claim(turn: Turn, payload: TurnFinishIn) -> None:
    if payload.claimed_at is not None and turn.claimed_at != payload.claimed_at:
        raise ProtocolError(409, "Turn not finishable", detail="this finish is for an earlier claim of the turn")


def finish(turn: Turn, payload: TurnFinishIn) -> Turn:
    """Finish a turn the calling runner claimed — THE call both channels make.

    Refuses a status a runner may not report (422), a turn it never claimed (409) and a
    finish for another claim than the one the turn is on (409, `payload.claimed_at`: the
    turn was queued again and claimed again, so this report is about a run that is over).
    A runner drops a finish answered 409. An already-terminal turn is an idempotent no-op."""
    if payload.status not in RUNNER_FINISH_STATUSES:
        raise ProtocolError(422, "Invalid finish", detail="finish status must be done|failed|cancelled")
    _refuse_other_claim(turn, payload)
    status, note = payload.status, payload.result_note
    if payload.capped_attempt and payload.status == Turn.FAILED:
        # Before anything below is recorded on the turn: what this delivery would write
        # (its session, its timings) belongs to the next one once it is queued again.
        # The same attempt reported twice is one report: by then the turn is queued, or
        # running somewhere else, and not this caller's to end.
        claimed_by = turn.claimed_by_id
        if services.requeue_capped(turn, attempt=payload.capped_attempt, note=note):
            # Queued again behind its session's binding, on the box that just paused:
            # a capped laptop moves the session so the message runs elsewhere now.
            from apps.canopy_sessions import cap_pause  # noqa: PLC0415 — canopy_sessions imports harness

            transaction.on_commit(lambda pk=turn.pk, rid=claimed_by: cap_pause.after_turn(pk, rid))
            return turn
        if services.capped_before(turn) == payload.capped_attempt:
            return turn
        if services.stop_asked(turn):
            status = Turn.CANCELLED
        else:
            note = f"{note} — send it again once the limit resets."
    # Record the session BEFORE the terminal check: a re-reported finish is otherwise
    # a no-op, and this is the only moment the runner tells us which emdash session
    # the turn drove. Never blank an existing value — the first report wins.
    if payload.session_key and not turn.session_key:
        key = payload.session_key[:200]
        if Turn.objects.filter(pk=turn.pk, session_key="", **_claim_of(payload)).update(session_key=key):
            turn.session_key = key
    # Before the terminal check and before finishing, for the same reason as the
    # session key: the finish is the runner's one report of its own timings, and the
    # reply push that finishing starts reads them.
    _record_latency(turn, payload.latency)
    _record_loaded_plugins(turn, payload.loaded_plugins)
    memory_use.record(turn, payload.memory_use)
    if turn.status in Turn.TERMINAL:
        return turn  # idempotent finish
    # Read the state BEFORE finishing: a non-terminal result is ambiguous. It
    # means either "you tried to finish a turn you never claimed" (the 409) or
    # "your sessionless failure was put back on the queue" (services.finish_turn's
    # requeue — a SUCCESSFUL finish that legitimately lands on QUEUED). Only the
    # executing case can produce the second, so that is what tells them apart.
    was_executing = turn.status in routing.EXECUTING
    result = services.finish_turn(turn, status=status, result_note=note, claimed_at=payload.claimed_at)
    if not (result.status == Turn.QUEUED and was_executing):
        # The turn may have moved to another claim since it was read above; the writes were
        # guarded on this one, so say that nothing was done. (Queued: this finish did that.)
        _refuse_other_claim(result, payload)
    if result.status not in Turn.TERMINAL and not was_executing:
        raise ProtocolError(409, "Turn not finishable", detail=f"status={result.status}")
    return result
