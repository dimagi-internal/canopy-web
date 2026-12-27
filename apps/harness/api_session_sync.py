"""/api/harness runner <-> chat-session sync: resolving and recording a turn's
session, the runner's session reports, stream/backfill/close/menu-answer sync,
admission notices and session backfills.

Registered on the harness router (`api.router`), in the order api.py imports
this module, so the schema and the MCP tool names are unchanged."""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import logging
import uuid

from django.db.models import OuterRef, Prefetch, Q, Subquery
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from ninja.errors import HttpError

from apps.agents.gates import agent_for_read
from apps.agents.holding import runner_may_hold_agent
from apps.agents.models import Agent, AgentGoogleMint
from apps.api.route_gates import gate
from apps.canopy_sessions import control, handoff, pack_checks
from apps.canopy_sessions import services as chat_services
from apps.canopy_sessions.coaching import full_upload_session_ids
from apps.canopy_sessions.models import HandoffArchive, Message, RunnerBinding, Session, SessionHandoff
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import runner_projects, runner_sync, session_sync
from . import runners as harness_runners
from . import services as harness_services

# The one harness router and the helpers every harness route shares; api.py
# imports this module after defining them.
from .api import (  # noqa: E402
    router,
    runner_or_404,
)
from .models import (
    Runner,
    Turn,
)
from .runner_requirements import is_sensitive_data_box
from .schemas import (
    AdmissionNoticeClaimIn,
    AdmissionNoticeClaimOut,
    AdmissionNoticeReportIn,
    BackfillSyncOut,
    BackfillWriteOut,
    CloseResultsIn,
    CloseResultsOut,
    CloseSyncOut,
    HandoffAckOut,
    HandoffCapturedIn,
    HandoffCloseIn,
    PackCheckIn,
    PackCheckOut,
    HandoffPartIn,
    HandoffPartOut,
    HandoffRestoredIn,
    HandoffSyncOut,
    KeptConversationsIn,
    KeptConversationsOut,
    MenuAnswerResultIn,
    MenuAnswerResultOut,
    MenuAnswerSyncOut,
    RecordSessionIn,
    ReportSessionsIn,
    ResolveSessionIn,
    ResolveSessionOut,
    RunnerSyncOut,
    SessionBackfillIn,
    SessionInterruptResultIn,
    SessionInterruptSyncOut,
    SessionMenuIn,
    SessionMenuOut,
    SessionReportOut,
    SessionStreamIn,
    SessionSubagentsIn,
    StreamPostOut,
    StreamSyncOut,
)

logger = logging.getLogger(__name__)

#: Published operationIds keep the label of the module these routes moved out of
#: (apps/api/api.py `_app_label`): an operationId is an MCP tool name.
OPERATION_LABEL = "harness"


def _project_workspace_or_404(request: HttpRequest, ws_slug: str):
    """Tenant-gate a project session's workspace, mirroring agent_for_read for the
    agent case. A project link has no agent to derive tenancy from, so without
    this any runner could read another user's rolling `summary` by guessing
    thread_key.

    The workspace is passed EXPLICITLY (from the turn the runner is executing, via
    TurnOut.workspace_slug), not derived from a default: the owner may belong to
    several workspaces, and a project turn already carries the one it belongs to.
    The owner must be a member of it. Same 404-not-403 rule: a non-member gets
    404, never a disclosure that the workspace exists.
    """
    if not ws_slug or not wsvc.is_member(request.user, ws_slug):
        raise HttpError(404, "workspace not found")
    ws = Workspace.objects.filter(slug=ws_slug).first()
    if ws is None:
        raise HttpError(404, "workspace not found")
    return ws


@router.post("/runners/{runner_id}/resolve-session", response=ResolveSessionOut)
# + membership of the agent / project workspace
@gate(
    "runner",
    "member",
    kind="runner-protocol",
    viewer_write=(
        "runner protocol; the runner gate (owner) is the real check, membership only scopes the agent"
    ),
)
def resolve_session(request: HttpRequest, runner_id: uuid.UUID, payload: ResolveSessionIn):
    """Given (target, thread_key), tell THIS runner whether it can reuse an existing
    emdash session (it owns the live hint) or must spawn fresh + rehydrate context.
    Runner-scoped because reuse depends on the caller's macOS host."""
    runner = runner_or_404(request, runner_id)
    if payload.project:
        ws = _project_workspace_or_404(request, payload.workspace)
        return session_sync.resolve_session(
            None, payload.thread_key, runner, project=payload.project, workspace=ws,
            turn_id=payload.turn_id,
        )
    agent = _held_agent(request, runner, payload.agent_slug)
    return session_sync.resolve_session(agent, payload.thread_key, runner, turn_id=payload.turn_id)


def _held_agent(request: HttpRequest, runner: Runner, slug: str):
    """The agent whose thread binding this runner asks about or moves to itself.

    Reading the agent is not enough: `record-session` points the agent's chat
    binding at THIS box (and `session-stream` then accepts its rows), and
    `resolve-session` answers with the thread's summary. Only a box that may run
    the agent's turns has any business doing either, so any other is a 404, the
    same answer as an agent it cannot see."""
    agent = agent_for_read(request, slug)
    if not runner_may_hold_agent(runner, agent):
        raise HttpError(404, "agent not found")
    return agent


@router.post("/runners/{runner_id}/record-session", response=ResolveSessionOut)
@gate(
    "runner",
    "member",
    kind="runner-protocol",
    viewer_write=(
        "runner protocol; the runner gate (owner) is the real check, membership only scopes the agent"
    ),
)
def record_session(request: HttpRequest, runner_id: uuid.UUID, payload: RecordSessionIn):
    """Upsert the durable link and point its live-session hint at THIS runner/host,
    after a session was created or reused for the thread. Returns the fresh resolution."""
    runner = runner_or_404(request, runner_id)
    try:
        return _record_session(request, runner, payload)
    except HttpError:
        raise
    except Exception:
        # The response is the generic problem body with nothing to tell which line
        # raised. Name the inputs that pick the branch, then re-raise unchanged.
        logger.exception(
            "record-session failed: runner=%s agent=%s project=%r thread_key=%r "
            "session_key=%r turn_id=%s",
            runner.pk, payload.agent_slug, payload.project, payload.thread_key,
            payload.session_key, payload.turn_id,
        )
        raise


def _record_session(request: HttpRequest, runner: Runner, payload: RecordSessionIn):
    # The turn this session is being made for, when the runner names one it holds:
    # a new session takes its title and its parent from it.
    turn = None
    if payload.turn_id:
        turn = (Turn.objects.select_related("agent", "chat_session__agent")
                .filter(pk=payload.turn_id, claimed_by=runner).first())
    if payload.project:
        ws = _project_workspace_or_404(request, payload.workspace)
        try:
            session_sync.record_session(
                None, payload.thread_key, runner=runner, project=payload.project, workspace=ws,
                session_key=payload.session_key, session_id=payload.session_id,
                agent_task_ext_id=payload.agent_task_ext_id, summary=payload.summary,
                title=payload.title, turn=turn,
            )
        except session_sync.ThreadSessionNotFound:
            raise HttpError(404, "session not found")
        return session_sync.resolve_session(
            None, payload.thread_key, runner, project=payload.project, workspace=ws
        )
    agent = _held_agent(request, runner, payload.agent_slug)
    title = payload.title
    if turn is not None:
        # The server names the session from the turn when it knows it: the email's
        # subject, the schedule's name — never the raw command a cloud turn's
        # prompt often is ("/ace:turn --thread …").
        title = session_sync.turn_session_title(turn, payload.title)
    try:
        session_sync.record_session(
            agent, payload.thread_key, runner=runner,
            session_key=payload.session_key, session_id=payload.session_id,
            agent_task_ext_id=payload.agent_task_ext_id, summary=payload.summary,
            title=title, turn=turn,
        )
    except session_sync.ThreadSessionNotFound:
        # A session id that is not this agent's, or sits in a tenant the runner's
        # owner is not in: refused as if it did not exist, and nothing rebound.
        raise HttpError(404, "session not found")
    if payload.turn_id and payload.session_key:
        session_sync.stamp_turn_session(payload.turn_id, runner, payload.session_key)
    return session_sync.resolve_session(agent, payload.thread_key, runner)


@router.post("/runners/{runner_id}/sessions", response=SessionReportOut)
@gate("runner", kind="runner-protocol")
def report_sessions(request: HttpRequest, runner_id: uuid.UUID, payload: ReportSessionsIn):
    """The runner reports the open emdash sessions it can see. Wholesale per runner.
    Owner-gated via _runner_or_404 (404, not 403). Sessions are tenant-owned: a NEW
    session follows its project's agent when the project names one, else the
    runner owner's default session workspace (`/api/me/session-workspace/`), else
    the runner's workspace. An existing session is never re-filed."""
    runner = runner_or_404(request, runner_id)
    ws = runner.workspace
    if ws is None:
        raise HttpError(404, "runner has no workspace")
    skipped: list = []
    count = session_sync.replace_reported_sessions(
        runner, ws, payload.sessions, payload.archived, complete=payload.complete,
        skipped=skipped, digest=session_sync.report_digest(payload.model_dump_json()),
    )
    return SessionReportOut(count=count, skipped=len(skipped))


def _is_canopys(runner, binding) -> bool:
    """Whether this box may ship this session's transcript: an agent's session, one
    canopy itself started with no repo, or one in a repo the box's owner opted into
    (`Runner.opts_in`). A session mirrored before its repo left the opt-in stays,
    but nothing more of it ships."""
    project = binding.session.emdash_project
    return bool(binding.session.agent_id) or not project or runner.opts_in(project)


@router.get("/runners/{runner_id}/streams", response=StreamSyncOut)
@gate("runner")
def list_streams(request: HttpRequest, runner_id: uuid.UUID):
    """Every session this runner backs, with what the server already holds of each.

    Not only the watched ones: the transcript is
    the durable record, so the runner persists it whether or not anyone has the
    session open.

    `live` decides only whether rows FAN OUT to watching clients, never whether
    they are persisted.

    `first_index`/`last_index` bound what the server holds, so the runner can tell
    "ship only what is new" from "ship the history I am missing" — a Max alone can
    only ever append above the high-water mark and so can never fill a hole below
    it."""
    return streams_for(runner_or_404(request, runner_id))


def streams_for(runner) -> dict:
    """`list_streams`'s answer for `runner` (also part of `/sync`)."""
    if is_sensitive_data_box(runner):
        # A sensitive-data box keeps its transcripts to itself: nothing to tail.
        return {"streams": []}
    # The owner's coaching opt-in (a live SessionReviewGrant) tells this box to
    # ship its owner's own sessions in FULL — including ones no longer active, so
    # a coach reads whole conversations rather than whatever happened to stream
    # before they closed. The person's machine choosing to send; canopy never
    # reaches down for them. Empty for an uncoached owner (the old behaviour).
    full = full_upload_session_ids(runner)
    # This binding's session's messages in the current epoch (see below).
    _epoch_messages = Message.objects.filter(
        session_id=OuterRef("session_id"), turn_index__gte=OuterRef("index_offset")
    )
    bindings = (
        RunnerBinding.objects.select_related("session")
        # `emdash_project` reads an agent chat's agent slug: one read of every agent's slug,
        # not one per binding (an agent's box backs hundreds of its chats).
        .prefetch_related(Prefetch("session__agent", queryset=Agent.objects.only("id", "slug")))
        .filter(runner=runner)
        .filter(Q(session__status=Session.ACTIVE) | Q(session_id__in=full))
        # Its person deleted its words: never asked of this box again, coached or not.
        .filter(session__content_deleted_at__isnull=True)
        .exclude(session_key="")
        # ACTIVE only (bar the coached ones above). Widening this from `stream_desired` to "every session"
        # would otherwise sweep in every session the box has ever held — labs
        # accumulated 71 at one point — and re-ship each one's full history on
        # every runner restart, for conversations that are retired and whose
        # transcripts are not growing. An archived session is not abandoned,
        # though: `drain_backfills` is a separate path this filter does not
        # touch, so an explicit "Load full session" on one still works. Eager for
        # live sessions, on demand for retired ones.
        # Scoped to the CURRENT EPOCH, and reported in the RUNNER's own ordinal
        # space (see RunnerBinding.index_offset). Both halves matter for a
        # transferred session, and for opposite reasons:
        #   - the filter, because rows inherited from the previous box are not in
        #     this runner's transcript at all. An unfiltered Min/Max would hand it
        #     a high-water mark it can never reach, so every record of the live
        #     conversation would sit BELOW the marker and never ship — the same
        #     failure as reusing a task name, reached by preserving history.
        #   - the subtraction, because the runner compares these against ordinals
        #     it computes from its OWN file. It needs no knowledge of the offset:
        #     the shift is applied on write (persist_transcript_rows) and undone
        #     here, so both directions stay inside the server.
        # Offset 0 (never transferred) makes the filter cover everything and the
        # subtraction a no-op, i.e. the previous behaviour byte for byte.
        #
        # Two index probes per binding, not a JOIN + GROUP BY. The aggregate form
        # joined every message of every session and grouped by every column of the
        # binding AND the session (JSON blobs included), which spilled ~580 temp
        # blocks to disk per call; it was canopy-web's costliest statement on the
        # shared RDS (29k calls, 1,654 s). Each subquery is an ordered LIMIT 1 on the
        # (session, turn_index) unique index, and returns the same Min/Max.
        .annotate(
            _first_index=Subquery(
                _epoch_messages.order_by("turn_index").values("turn_index")[:1]
            ),
            _last_index=Subquery(
                _epoch_messages.order_by("-turn_index").values("turn_index")[:1]
            ),
        )
    )

    def _local(marker, offset):
        """A server-space marker in the runner's own ordinal space. None stays
        None — "I hold nothing of this transcript", which is what a freshly
        transferred session is, and it tells the runner to ship from the top."""
        return None if marker is None else max(int(marker) - int(offset or 0), 0)

    return {"streams": [
        {"session_id": str(b.session_id), "session_key": b.session_key,
         # emdash_project, never `project`: an agent chat leaves `project` blank
         # and its worktree lives under the agent's own repo. Sending "" here is
         # what stopped agent sessions ever being streamed or backfilled.
         "project": b.session.emdash_project,
         "last_index": _local(b._last_index, b.index_offset),
         "first_index": _local(b._first_index, b.index_offset),
         "live": b.stream_desired,
         # What the markers above are markers INTO. They are per-file ordinals, so
         # a runner reading a different transcript must discard them rather than
         # resume against them.
         "transcript_id": b.transcript_id,
         # Coaching: ship this session's whole history (once) and keep it current.
         # `archived` lets the runner stop re-reading a retired one once caught up.
         "ship_full": b.session_id in full,
         "archived": b.session.status != Session.ACTIVE}
        for b in bindings if _is_canopys(runner, b)
    ]}


@router.post("/runners/{runner_id}/session-stream", response=StreamPostOut)
@gate("runner", kind="runner-protocol")  # session must be bound to this runner
def post_session_stream(request: HttpRequest, runner_id: uuid.UUID, payload: SessionStreamIn):
    """The runner ships live conversational events for a session it backs. For a
    transcript-sourced session, events carrying a transcript ordinal are
    PERSISTED as Message rows first (the transcript is the durable source); then,
    while someone is watching, every event — user lines included — fans out to the
    session's viewers, each carrying the stored row's id and `turn_index`, so a
    row that arrives live is the same row a reload returns."""
    runner = runner_or_404(request, runner_id)
    binding = (
        RunnerBinding.objects.select_related("session")
        .filter(session_id=payload.session_id, runner=runner).first()
    )
    if binding is None:
        # A confined turn is never this session's binding, so its reply arrives
        # here unbound: accepted only from the runner that ran it, while it runs or
        # just after it ends (`_turn_end_session`).
        session = _turn_end_session(runner, payload.session_id, payload.transcript_id)
        if session is None:
            raise HttpError(404, "session not bound to this runner")
        return {"count": session_sync.ingest_turn_end_rows(
            session, transcript_id=payload.transcript_id, events=payload.events)}
    return {"count": session_sync.ingest_session_stream(
        binding, transcript_id=payload.transcript_id, events=payload.events)}


#: How long after a confined turn ends its runner may still ship its rows (a retry).
TURN_END_SHIP_WINDOW = dt.timedelta(minutes=15)


def _turn_end_session(runner, session_id, transcript_id: str = ""):
    """The session, when `runner` claimed a CONFINED turn in it that is running or
    ended within `TURN_END_SHIP_WINDOW`, these rows are THAT turn's transcript, and
    the runner may still hold the session's agent; else None. The only standing an
    unbound runner has to write a session's rows.

    Which transcript is the turn's: the Claude session id it reports at finish
    (`Turn.session_key`), or — while it runs, before anything recorded one — the
    first one it ships, stamped on the turn then (first write wins). A box cannot
    ship a second transcript into the conversation under the same turn."""
    transcript_id = (transcript_id or "")[:200]
    if not transcript_id:
        return None
    live_states = (Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN)
    live = Q(status__in=live_states)
    recent = Q(finished_at__gte=timezone.now() - TURN_END_SHIP_WINDOW)
    turns = (Turn.objects.select_related("chat_session", "chat_session__agent")
             .filter(chat_session_id=session_id, claimed_by=runner).exclude(capability="")
             .filter(live | recent).order_by("-created_at"))
    for turn in turns:
        ours = turn.session_key == transcript_id or (
            not turn.session_key and turn.status in live_states
            and Turn.objects.filter(pk=turn.pk, session_key="").update(session_key=transcript_id))
        if not ours:
            continue
        session = turn.chat_session
        if session.agent_id is None or not runner_may_hold_agent(runner, session.agent):
            return None
        return session
    return None


@router.get("/runners/{runner_id}/backfills", response=BackfillSyncOut)
@gate("runner")
def list_backfills(request: HttpRequest, runner_id: uuid.UUID):
    """Sessions this runner has been asked to ship full history for."""
    return backfills_for(runner_or_404(request, runner_id))


def backfills_for(runner) -> dict:
    """`list_backfills`'s answer for `runner` (also part of `/sync`)."""
    if is_sensitive_data_box(runner):
        # Never asked of a sensitive-data box (`transcript_read.backfill_refused`).
        return {"backfills": []}
    bindings = (
        RunnerBinding.objects.select_related("session")
        .prefetch_related(Prefetch("session__agent", queryset=Agent.objects.only("id", "slug")))  # `emdash_project`
        .filter(runner=runner, backfill_requested=True, session__content_deleted_at__isnull=True)
    )
    return {"backfills": [
        {"session_id": str(b.session_id), "session_key": b.session_key,
         "project": b.session.emdash_project}
        for b in bindings if _is_canopys(runner, b)
    ]}


@router.get("/runners/{runner_id}/closes", response=CloseSyncOut)
@gate("runner")
def list_closes(request: HttpRequest, runner_id: uuid.UUID):
    """Sessions this runner has been asked to close and has not closed yet.

    The twin of `/menu-answers`: `close_session` relays a WS frame, and a frame
    published while the control channel is down is discarded silently while the
    API answers `ok:true`. Drained on the poll tick, so a lost frame costs a tick
    rather than leaving the emdash task open and the session active forever.
    """
    return closes_for(runner_or_404(request, runner_id))


def closes_for(runner) -> dict:
    """`list_closes`'s answer for `runner` (also part of `/sync`)."""
    bindings = (
        RunnerBinding.objects.select_related("session")
        .prefetch_related(Prefetch("session__agent", queryset=Agent.objects.only("id", "slug")))  # `emdash_project`
        .filter(runner=runner, close_requested=True)
        .exclude(session_key="")
    )
    return {"closes": [
        {"session_id": str(b.session_id), "session_key": b.session_key,
         # The binding's own copy first: it survives the agent being deleted,
         # which blanks the session's (derived from the agent's slug).
         "project": b.emdash_project or b.session.emdash_project, "close_error": b.close_error}
        for b in bindings
    ]}


# ---- transfers carry the work: the runners' half of canopy_sessions/handoff.py ----

def _handoff_for(runner, handoff_id: uuid.UUID, *, side: str):
    """The handoff, if `runner` is its source (`side="source"`) or the box that
    restores it (`"target"`: the transfer's target, or the box the session is on
    now, for a late restore). Anything else is the same 404 as no such id."""
    h = (SessionHandoff.objects.select_related("source_runner", "target_runner", "session")
         .filter(pk=handoff_id).first())
    # A session whose words its person deleted takes no late snapshot and gives none out.
    if h is None or h.session.content_deleted_at is not None:
        raise HttpError(404, "no such handoff")
    if side == "source" and h.source_runner_id == runner.id:
        return h
    if side == "target" and runner.id in (h.target_runner_id, RunnerBinding.objects.filter(
            session_id=h.session_id).values_list("runner_id", flat=True).first()):
        return h
    raise HttpError(404, "no such handoff")


def _ack(h) -> dict:
    return {"capture_status": h.capture_status, "restore_status": h.restore_status,
            "close_status": h.close_status}


@router.get("/runners/{runner_id}/handoffs", response=HandoffSyncOut)
@gate("runner")
def list_handoffs_due(request: HttpRequest, runner_id: uuid.UUID):
    """What this runner owes as the SOURCE of a transfer: worktrees to pack and
    tasks to close. Drained on the poll tick above the pause gate, like closes —
    a box parked because its account is out of tokens still hands its work over."""
    runner = runner_or_404(request, runner_id)
    return {"handoffs": handoff.due_for(runner) + pack_checks.due(runner)}


@router.post("/runners/{runner_id}/pack-checks", response=PackCheckOut)
@gate("runner", kind="runner-protocol")  # only a session this runner, leaving, was asked about
def post_pack_check(request: HttpRequest, runner_id: uuid.UUID, payload: PackCheckIn):
    """The answer to a `check` in `/handoffs`: could this session's files be packed whole now?
    Its run is stopped, to move it off a machine that is leaving, only once they could."""
    return {"recorded": pack_checks.record(runner_or_404(request, runner_id), str(payload.session_id),
                                           ok=payload.ok, why=payload.why, work=payload.work, held=payload.held)}


@router.post("/runners/{runner_id}/handoffs/{handoff_id}/archive", response=HandoffPartOut)
@gate("runner", kind="runner-protocol")  # only a handoff this runner is the source of
def post_handoff_part(request: HttpRequest, runner_id: uuid.UUID, handoff_id: uuid.UUID,
                      payload: HandoffPartIn):
    """One chunk of the packed worktree, in order (part 0 starts over)."""
    h = _handoff_for(runner_or_404(request, runner_id), handoff_id, side="source")
    try:
        data = base64.b64decode(payload.data, validate=True)
        return {"received": handoff.receive_part(h, part=payload.part, parts=payload.parts,
                                                 data=data)}
    except (binascii.Error, ValueError) as exc:
        raise HttpError(422, str(exc))


@router.post("/runners/{runner_id}/handoffs/{handoff_id}/captured", response=HandoffAckOut)
@gate("runner", kind="runner-protocol")  # only a handoff this runner is the source of
def post_handoff_captured(request: HttpRequest, runner_id: uuid.UUID, handoff_id: uuid.UUID,
                          payload: HandoffCapturedIn):
    """The source's answer: packed (the archive is complete and matches
    `manifest.sha256`), or could not and why — which sends the transfer on with
    NO SNAPSHOT and keeps this task open, since it holds the only copy. `nothing`:
    there was no worktree to pack, so nothing can be lost and the task closes."""
    h = _handoff_for(runner_or_404(request, runner_id), handoff_id, side="source")
    return _ack(handoff.record_capture(h, ok=payload.ok, manifest=payload.manifest,
                                       error=payload.error, nothing=payload.nothing))


@router.post("/runners/{runner_id}/handoffs/{handoff_id}/close-result", response=HandoffAckOut)
@gate("runner", kind="runner-protocol")  # only a handoff this runner is the source of
def post_handoff_close(request: HttpRequest, runner_id: uuid.UUID, handoff_id: uuid.UUID,
                       payload: HandoffCloseIn):
    """Whether the source's task is gone. A failure stays due (retried next tick)
    and raises an alert with its reason."""
    h = _handoff_for(runner_or_404(request, runner_id), handoff_id, side="source")
    return _ack(handoff.record_close(h, ok=payload.ok, error=payload.error))


@router.get("/runners/{runner_id}/handoffs/{handoff_id}/archive",
            summary="The packed work a transfer onto this runner carries")
@gate("runner")  # only the box restoring it
def get_handoff_archive(request: HttpRequest, runner_id: uuid.UUID, handoff_id: uuid.UUID):
    """The tar.gz the source packed, for the box that restores it."""
    h = _handoff_for(runner_or_404(request, runner_id), handoff_id, side="target")
    archive = HandoffArchive.objects.filter(handoff=h).first()
    if archive is None or not archive.data:
        raise HttpError(404, "this handoff holds no snapshot")
    return HttpResponse(bytes(archive.data), content_type="application/gzip")


@router.post("/runners/{runner_id}/handoffs/{handoff_id}/restored", response=HandoffAckOut)
@gate("runner", kind="runner-protocol")  # only the box restoring it
def post_handoff_restored(request: HttpRequest, runner_id: uuid.UUID, handoff_id: uuid.UUID,
                          payload: HandoffRestoredIn):
    """The restore's report. Only a verified one (`ok`) lets the source close its
    task; anything else keeps it open and raises an alert."""
    h = _handoff_for(runner_or_404(request, runner_id), handoff_id, side="target")
    if payload.report.get("late_clones"):
        return _ack(handoff.record_late_clones(h, payload.report))
    return _ack(handoff.record_restore(h, payload.report))


@router.post("/runners/{runner_id}/kept-conversations", response=KeptConversationsOut)
@gate("runner", kind="runner-protocol")  # only sessions this runner ran turns in
def kept_conversations(request: HttpRequest, runner_id: uuid.UUID, payload: KeptConversationsIn):
    """Which of the sensitive conversations this box keeps a Claude session for are
    still open.

    A sensitive conversation's box keeps its session between turns, so its next turn
    resumes it, until the conversation has been idle a day or is closed. Its turns are confined,
    so it has no `RunnerBinding` and `/closes` never names it: the box asks here
    instead, on its sweep. A conversation is open while it exists, is not archived,
    and this runner claimed a confined turn in it; the box forgets every other.
    """
    runner = runner_or_404(request, runner_id)
    ids = []
    for raw in payload.session_ids:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    ran_here = (Turn.objects.filter(claimed_by=runner, chat_session_id__in=ids)
                .exclude(capability="").values("chat_session_id"))
    open_ = (Session.objects.filter(pk__in=ran_here).exclude(status=Session.ARCHIVED)
             .values_list("pk", flat=True))
    return {"open": sorted(str(pk) for pk in open_)}


@router.post("/runners/{runner_id}/close-results", response=CloseResultsOut)
@gate("runner", kind="runner-protocol")  # only this runner's bindings
def post_close_results(request: HttpRequest, runner_id: uuid.UUID, payload: CloseResultsIn):
    """The runner reports what became of its attempts to close sessions.

    A failure is recorded on the session (`close_error`) so Supervisor can say
    "Close failed: <reason>" and offer a Retry; a success clears it. Every close
    path reports here, including the menu bar's "Close sessions", which has no
    server-side request behind it. Matched on (this runner, project, task name);
    a result for a task the server does not know is ignored.
    """
    runner = runner_or_404(request, runner_id)
    now = timezone.now()
    updated = 0
    for r in payload.results:
        if not r.session_key:
            continue
        # The project is half the key (task names repeat across projects). A
        # binding written before the project was recorded carries a blank, so a
        # named project also matches a blank one — never a DIFFERENT project.
        where = Q(emdash_project=r.project)
        if r.project:
            where |= Q(emdash_project="")
        bindings = RunnerBinding.objects.filter(runner=runner, session_key=r.session_key).filter(where)
        if r.ok:
            updated += bindings.exclude(close_error="").update(close_error="", close_error_at=None)
        else:
            reason = (r.error or "").strip() or "the runner could not close it"
            updated += bindings.update(close_error=reason[:300], close_error_at=now)
    return {"updated": updated}


@router.get("/runners/{runner_id}/menu-answers", response=MenuAnswerSyncOut)
@gate("runner")
def list_menu_answers(request: HttpRequest, runner_id: uuid.UUID):
    """Answers a human has given that this runner has not pressed yet.

    The WS control frame is the fast path; this is the one that makes the answer
    SURVIVE. A frame published while the runner's control channel is down goes to
    a Channels group with no consumer and is discarded — and because the runner
    still heartbeats over REST it reads ONLINE the whole time, so the API answers
    `ok:true` and nothing records the loss.
 

    Drained on the poll tick the runner already runs, same as `/backfills`.
    """
    return menu_answers_for(runner_or_404(request, runner_id))


def menu_answers_for(runner) -> dict:
    """`list_menu_answers`'s answer for `runner` (also part of `/sync`)."""
    bindings = (
        RunnerBinding.objects.select_related("session")
        .prefetch_related(Prefetch("session__agent", queryset=Agent.objects.only("id", "slug")))  # `emdash_project`
        .filter(runner=runner)
        .exclude(pending_answer__isnull=True)
        .exclude(session_key="")
    )
    return {"answers": [
        {"session_id": str(b.session_id), "session_key": b.session_key,
         "project": b.session.emdash_project,
         "answer_id": (b.pending_answer or {}).get("id") or "",
         "option": (b.pending_answer or {}).get("option"),
         "selections": (b.pending_answer or {}).get("selections"),
         "texts": (b.pending_answer or {}).get("texts")}
        for b in bindings
    ]}


@router.post("/runners/{runner_id}/menu-answer-result", response=MenuAnswerResultOut)
@gate("runner", kind="runner-protocol")
def post_menu_answer_result(request: HttpRequest, runner_id: uuid.UUID,
                            payload: MenuAnswerResultIn):
    """The runner reports what became of an answer, which retires it.

    Matched on `answer_id`: applying an answer twice means a SECOND keystroke into
    a session that has already moved on, so a result for an answer that has since
    been replaced must NOT clear the newer one.
    """
    runner = runner_or_404(request, runner_id)
    binding = RunnerBinding.objects.filter(
        session_id=payload.session_id, runner=runner).first()
    if binding is None:
        return {"ok": False}
    current = (binding.pending_answer or {}).get("id")
    if not current or current != payload.answer_id:
        return {"ok": False}
    binding.pending_answer = None
    binding.save(update_fields=["pending_answer"])
    return {"ok": True}


@router.get("/runners/{runner_id}/session-interrupts", response=SessionInterruptSyncOut)
@gate("runner")
def list_session_interrupts(request: HttpRequest, runner_id: uuid.UUID):
    """Stops a person asked of a session on this runner that it has not carried
    out yet. The `session_interrupt` control frame is the doorbell; this is the
    record, drained on the poll tick, so a frame lost while the control channel
    was down costs a tick rather than the stop. A request older than
    `control.INTERRUPT_TTL` is not offered."""
    return session_interrupts_for(runner_or_404(request, runner_id))


def session_interrupts_for(runner) -> dict:
    """`list_session_interrupts`'s answer for `runner` (also part of `/sync`)."""
    bindings = (
        RunnerBinding.objects.select_related("session")
        .prefetch_related(Prefetch("session__agent", queryset=Agent.objects.only("id", "slug")))  # `emdash_project`
        .filter(runner=runner)
        .exclude(pending_interrupt__isnull=True)
        .exclude(session_key="")
    )
    return {"interrupts": [
        {"session_id": str(b.session_id), "session_key": b.session_key,
         "project": b.emdash_project or b.session.emdash_project,
         "interrupt_id": (b.pending_interrupt or {}).get("id") or ""}
        for b in bindings if control.interrupt_live(b.pending_interrupt)
    ]}


@router.post("/runners/{runner_id}/session-interrupt-result", response=MenuAnswerResultOut)
@gate("runner", kind="runner-protocol")
def post_session_interrupt_result(request: HttpRequest, runner_id: uuid.UUID,
                                  payload: SessionInterruptResultIn):
    """The runner reports what became of a stop, which retires it. Matched on
    `interrupt_id`, so a result for a stop since replaced leaves the newer one."""
    runner = runner_or_404(request, runner_id)
    retired = (RunnerBinding.objects
               .filter(session_id=payload.session_id, runner=runner,
                       pending_interrupt__id=payload.interrupt_id)
               .update(pending_interrupt=None))
    return {"ok": bool(retired)}


@router.post("/runners/{runner_id}/session-menu", response=SessionMenuOut)
@gate("runner", kind="runner-protocol")  # only a session this runner holds
def post_session_menu(request: HttpRequest, runner_id: uuid.UUID, payload: SessionMenuIn):
    """A dialog the agent of one session on this runner is waiting on, or `menu:
    null` once it is not. A cloud runner's way to say what a laptop says inside
    its session report; answers come back through `/menu-answers`. `ok: false`
    when this runner does not hold the session."""
    runner = runner_or_404(request, runner_id)
    return {"ok": session_sync.report_session_menu(runner, payload.session_id, payload.menu)}


@router.post("/runners/{runner_id}/session-subagents", response=SessionMenuOut)
@gate("runner", kind="runner-protocol")  # only a session this runner holds
def post_session_subagents(request: HttpRequest, runner_id: uuid.UUID,
                           payload: SessionSubagentsIn):
    """What the subagents of one session on this runner are doing: which `Agent`
    call started each, whether it is running or done, its step count and latest
    step. The whole set each time it changes. `ok: false` when this runner does
    not hold the session."""
    runner = runner_or_404(request, runner_id)
    return {"ok": session_sync.report_session_subagents(
        runner, payload.session_id, payload.subagents)}


@router.post("/runners/{runner_id}/admission-notices", response=AdmissionNoticeClaimOut)
@gate("runner", kind="runner-protocol")  # + runner_may_hold_agent per notice
def claim_admission_notices(request: HttpRequest, runner_id: uuid.UUID,
                            payload: AdmissionNoticeClaimIn):
    """Automatic replies to rejected senders that canopy-web could not send,
    leased to this runner to send from the mailboxes it reads."""
    # The other half of an admission rule's sender notice:
    # canopy-web cannot refresh a desktop-client token, the runner's gog can.
    # Polled from the runner's mailbox tick; `apps/admission/runner_notices.py`.
    from apps.admission import runner_notices

    runner = runner_or_404(request, runner_id)
    notices = runner_notices.claim(runner, payload.mailboxes)
    return {"notices": [runner_notices.notice_out(n) for n in notices]}


@router.post("/runners/{runner_id}/admission-notices/{notice_id}", response=MenuAnswerResultOut)
@gate("runner", kind="runner-protocol")  # only a notice this runner holds
def report_admission_notice(request: HttpRequest, runner_id: uuid.UUID, notice_id: int,
                            payload: AdmissionNoticeReportIn):
    """What this runner did with an automatic reply it was leased."""
    from apps.admission import runner_notices

    runner = runner_or_404(request, runner_id)
    return {"ok": runner_notices.report(runner, notice_id, payload.outcome, payload.detail)}


@router.post("/runners/{runner_id}/session-backfill", response=BackfillWriteOut)
@gate("runner", kind="runner-protocol")  # session must be bound to this runner
def post_session_backfill(request: HttpRequest, runner_id: uuid.UUID, payload: SessionBackfillIn):
    """The runner ships a session's full transcript; the server writes Message rows
    once and clears the request. Runner-owned-binding gated."""
    from apps.canopy_sessions import transcript_ingest as chat_transcript_ingest

    runner = runner_or_404(request, runner_id)
    if is_sensitive_data_box(runner):
        # A whole transcript is never taken from a sensitive-data box, asked for or
        # not: a confined turn's reply reaches its session through the sealed
        # turn-end stream, and nothing else of it leaves the box.
        raise HttpError(409, "a sensitive-data runner ships no session history")
    binding = RunnerBinding.objects.filter(session_id=payload.session_id, runner=runner).first()
    if binding is None:
        raise HttpError(404, "session not bound to this runner")
    session = Session.objects.get(pk=payload.session_id)
    if session.content_deleted_at is not None:
        # Its person deleted its words. Accepted and dropped, so a box mid-ship stops.
        return {"written": 0}
    # The same write as the live path, transcript identity included: history from
    # a different transcript lands in its own epoch rather than merging into what
    # is held. Idempotent across chunks — the first one records the id, so the
    # rest of the ship matches and writes through.
    written = chat_transcript_ingest.write_backfill(
        session, [m.dict() for m in payload.messages], transcript_id=payload.transcript_id)
    # Only the LAST chunk clears the ask. A transcript is shipped in byte-budgeted
    # chunks (see SessionBackfillIn.final), and clearing on the first one would
    # retire the request while most of the history was still in flight — a ship
    # that then died would leave a permanently partial session with nothing left
    # to re-trigger it.
    if payload.final and binding.backfill_requested:
        binding.backfill_requested = False
        binding.save(update_fields=["backfill_requested", "updated_at"])
    if payload.final:
        chat_services.finish_rebuild(session)
    return {"written": written}


@router.get("/runners/{runner_id}/sync", response={200: RunnerSyncOut, 304: None},
            summary="Every piece of work this runner owes, behind an ETag")
@gate("runner")
def get_runner_sync(request: HttpRequest, runner_id: uuid.UUID, response: HttpResponse):
    """The drains in one read. `ETag` is the runner's sync version; send it back as
    `If-None-Match` and an unchanged version answers 304 with nothing else read.
    Every list is whole (never a diff since the last read), so a box that missed a
    doorbell, or a bump, finds the work on its next read."""
    runner = runner_or_404(request, runner_id)
    # The version comes off the row read above, BEFORE any of the rows below: work
    # recorded in between makes this answer newer than its tag, never older.
    tag = runner_sync.etag(runner.sync_version)
    if tag in [t.strip() for t in request.headers.get("If-None-Match", "").split(",")]:
        not_modified = HttpResponse(status=304)
        not_modified["ETag"] = tag
        return not_modified
    response["ETag"] = tag
    return sync_for(runner)


def sync_for(runner) -> dict:
    """`get_runner_sync`'s 200 body for `runner`."""
    executing = Turn.objects.filter(
        claimed_by=runner, status__in=[Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN]
    ).values_list("pk", flat=True)
    return {
        "version": runner.sync_version,
        "keeper_version": runner.keeper_version,
        **session_interrupts_for(runner),
        **menu_answers_for(runner),
        **closes_for(runner),
        **backfills_for(runner),
        "handoffs": handoff.due_for(runner) + pack_checks.due(runner),
        **streams_for(runner),
        "cancel_turn_ids": harness_services.cancel_requested_turn_ids(runner, [str(t) for t in executing]),
        "add_projects": [{"id": r.pk, "name": r.name, "repo_url": r.repo_url,
                          "requested_at": r.requested_at}
                         for r in runner_projects.owed(runner)],
        "mint_due": mint_due(runner),
        "sections": {name: fn(runner) for name, fn in sorted(runner_sync.SECTIONS.items())},
    }


def mint_due(runner) -> bool:
    """Whether `/mint/claim` has work for this box: its own sign-in asked to start or
    handed a code, or an agent's Google sign-in it was given."""
    if harness_runners.claim_runner_mint(runner) is not None:
        return True
    return AgentGoogleMint.objects.filter(runner=runner).filter(
        Q(status=AgentGoogleMint.REQUESTED)
        | (Q(status=AgentGoogleMint.COMPLETING) & ~Q(code=""))).exists()
