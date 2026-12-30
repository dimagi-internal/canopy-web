"""/api/harness turn routes: enqueue, list, read (events, messages, transcript),
caller context, start/finish/cancel, and the stuck-turn warning.

Registered on the harness router (`api.router`), in the order api.py imports
this module, so the schema and the MCP tool names are unchanged."""
from __future__ import annotations

import datetime as dt

import logging
import uuid

from django.http import HttpRequest, StreamingHttpResponse
from django.utils import timezone
from ninja import Query, Status
from ninja.errors import HttpError

from apps.agents.gates import agent_for_read
from apps.agents.models import Agent
from apps.api.errors import ProblemError, refusals
from apps.api.route_gates import gate
from apps.common import streaming
from apps.embedding import delegation
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from . import (
    claim_reach,
    clis,
    dispatch_approval,
    latency,
    ledger,
    riders,
    sensitivity,
    sent_to_fix,
    services,
    session_sync,
    turn_abort,
    turn_access,
    turn_asker,
    turn_gates,
)

# The one harness router and the helpers every harness route shares; api.py
# imports this module after defining them.
from .api import (  # noqa: E402
    ALLOWED_EVENT_KINDS,
    TRANSCRIPT_APPEND_MAX_BYTES,
    caller_context_turn_or_404,
    reporting_turn_or_404,
    router,
    turn_content_or_404,
    turn_or_404,
)
from .models import (
    Runner,
    Turn,
    agent_turns_q,
)
from .schemas import (
    CallerContextOut,
    EmdashSessionOut,
    TranscriptAppendIn,
    TranscriptAppendOut,
    TurnAbortIn,
    TurnCappedIn,
    LiveTextIn,
    LiveTextOut,
    PageBriefOut,
    TurnEnqueuedOut,
    TurnEventCountOut,
    TurnEventsIn,
    TurnEventsOut,
    TurnFinishIn,
    TurnIn,
    TurnMessagesOut,
    TurnOut,
    TurnStartIn,
    UnclaimableTurnOut,
)
from .turn_agent_tokens import turn_agent
from .turn_queries import site_turn_q, visible_turns_qs

logger = logging.getLogger(__name__)

#: Published operationIds keep the label of the module these routes moved out of
#: (apps/api/api.py `_app_label`): an operationId is an MCP tool name.
OPERATION_LABEL = "harness"


@router.get("/turns/unclaimable", response=list[UnclaimableTurnOut],
            summary="Queued turns no online runner can claim")
@gate("member", "session-acl", "turn-content")  # prompt blanked unless turn-content
def list_unclaimable_turns(request: HttpRequest):
    """A queued turn addressed to an agent/repo nothing declares sits forever with
    no signal (one sat 12h). Surfacing it turns a silent stall into a warning."""
    # A list: the read rule (pinned, or every membership in ONE tenant tree;
    # a caller in two trees who names none gets a 422).
    ws_slugs = wsvc.request_workspace_slugs(request)
    site_q = site_turn_q(request)
    rows = (claim_reach.unclaimable_queued_turns(request.user, ws_slugs=ws_slugs, turn_q=site_q)
            if site_q is not None else
            claim_reach.unclaimable_queued_turns(request.user, ws_slugs=ws_slugs))
    # Each row says whether the caller may cancel it, so the warning offers the
    # one fix that always works right where it is shown.
    turns = Turn.objects.select_related("agent", "chat_session").in_bulk([r["turn_id"] for r in rows])
    for r in rows:
        t = turns.get(uuid.UUID(r["turn_id"]))
        r["can_cancel"] = t is not None and not _cancel_refusal(request.user, t)
    return rows


@router.get("/turns/unclaimable/mine", response=list[UnclaimableTurnOut],
            summary="Queued turns no online runner can claim, in every workspace you are in")
@gate("member", "session-acl", "turn-content")  # list_unclaimable_turns per organisation
def list_my_unclaimable_turns(request: HttpRequest):
    """The same list as a user-level view, each organisation read on its own: what the
    supervisor page shows. Oldest first."""
    rows = wsvc.each_organisation(request, lambda: list_unclaimable_turns(request))
    return sorted(rows, key=lambda r: r["created_at"])


@router.post("/turns/", response={200: TurnEnqueuedOut, 201: TurnEnqueuedOut, **refusals(422)})
@gate("agent.work", kind="turn")  # agent and project turns alike
def enqueue_turn(request: HttpRequest, payload: TurnIn):
    """Queue a turn for a runner. Started from inside a canopy session? Pass
    `parent={turn, session}` (the caller-context hook prints both ids) so the
    session the runner makes for it records where it came from and includes that
    conversation's people. A turn names an `agent_slug` or a `project`, not both;
    a shape the target cannot take (a CLI, a pin, an origin) is a 422. An agent's
    login dispatching from inside a turn says who owns the session it makes —
    `ownership: managed` (an agent drives it to done and it reports back to its
    parent; it may outlive this turn) or `handoff` (a named person takes it over)
    with `handoff_reason` — or is refused 422 `ownership_required`; past a spawn cap
    it is 422 `spawn_cap`.

    `approved` carries the yes of the person in the dispatching turn into this one, with
    a short scope: only from inside a running turn that verified person started, and only
    when their own yes approves this agent's outbound (owner, admin, or an editor whose
    line is not manual-only); anything else is a 403 saying why. The turn records it,
    its brief and caller envelope state it, and it runs `auto` when they may grant that.

    `fixes` names the one record this turn is sent to fix, `{"kind": "finding" | "investigation", "id": n}`: inside
    that turn the agent may open it (`get_output`, `get_failure_investigation`) and mark it fixed (`set_output_status`
    with `done`, `resolve_failure_investigation`), with the proof asked of any agent, and nothing else. You must be able
    to manage the record yourself (else 403 or 404), and the agent must be a member of its workspace (422).

    `also_open` in the answer lists this agent's open work on the same pull request, issue
    or board task that you may read: send to that session instead and cancel this turn
    (`POST /turns/{id}/cancel`), or tell each of the other."""
    if getattr(request, "via_mcp", False) and turn_asker.of(request.user) is None:
        # The token middleware attaches the person a turn's login works for to a REST call and only notes the login of
        # an MCP one. The same dispatch on the same login is made for the same person: worked out here by the same
        # checks (a stored token, a lowered role, a finished or confined turn attach nobody).
        turn_asker.attach(request.user, getattr(request, "auth_credential", None))
    turn_gates.check_shape(payload)
    origin_ref = turn_gates.capped_origin_ref(request, payload)
    agent, workspace = turn_gates.resolve_target(request, payload)
    turn_gates.check_email_poster(request, payload, agent)
    pinned = turn_gates.resolve_pin(request, payload, agent, workspace)
    initiator = turn_gates.check_asker(request, payload, agent)
    reads_for = turn_gates.check_reads_for(request, payload, agent)
    # The person's yes, carried into the dispatch (dispatch_approval): checked against
    # the server's own record of who is in the turn, never the agent's word.
    approval = dispatch_approval.check(request, payload, agent)
    fixes = sent_to_fix.check(request, payload, agent)
    requested_mode = payload.turn_mode or ""
    requested_by = turn_asker.subject(request.user) if payload.turn_mode else None
    if approval is not None and approval["auto"] and not requested_mode:
        # Their yes is an admin's: the work runs auto, requested by them (the claim re-checks).
        requested_mode, requested_by = "auto", turn_asker.subject(request.user)
    # An agent dispatching for the person in its turn (turn_asker): enqueue_turn stamps
    # them on the turn, and they are who asked for its mode (the claim re-checks them).
    if (refused := clis.refusal(agent, payload.cli or "")) is not None:
        raise HttpError(422, refused)
    # Who owns the session the runner makes for it (canopy_sessions.ownership): an
    # agent's dispatch declares a mode, else 422 `ownership_required` / `spawn_cap`.
    from apps.canopy_sessions import close_policy, ownership  # noqa: PLC0415 — canopy_sessions imports harness

    # Mail joins its sender's own thread: whoever posts it starts no work of theirs.
    declared = ownership.NONE if payload.origin == Turn.ORIGIN_EMAIL else ownership.for_create(
        request.user, parent=payload.parent, asked=ownership.requested(payload),
        workspace_slug=agent.workspace_id if agent is not None else getattr(workspace, "slug", ""))

    turn, created = services.enqueue_turn(
        agent=agent,
        project=payload.project,
        workspace=workspace,
        origin=payload.origin,
        idempotency_key=payload.idempotency_key,
        prompt=dispatch_approval.carry_into(payload.prompt, approval),
        origin_ref=origin_ref,
        routing=payload.routing,
        enqueued_by=request.user,  # the human launching a manual / composer turn
        pinned_runner=pinned,
        # The CALLER is the asker for every postable origin except email, which a
        # runner posts on a stranger's behalf — enqueue_turn names that sender
        # itself. Passing the caller for email would record the runner's owner as
        # the person who wrote in.
        initiator=initiator,
        requested_turn_mode=requested_mode,
        requested_turn_mode_by=requested_by,
        # What the caller was running inside (overrides X-Canopy-Parent-*).
        parent=payload.parent,
        requested_cli=payload.cli or "",
        reads_for=reads_for,
        ownership=declared,
        closing=close_policy.Setting(payload.close_when_finished),
        dispatch_approval=approval,
        fixes=fixes,
    )
    from . import same_work, turn_access

    # What the agent already has open on the same thing, so two dispatches of one pull
    # request learn of each other. Mail joins its own thread and asks nothing here.
    turn.also_open = (same_work.also_open(turn, request.user)
                      if created and payload.origin != Turn.ORIGIN_EMAIL else [])
    # Through the same content gate the get/list routes use: a replay hands back
    # an existing row, and the caller sees of it only what they may read.
    return Status(201 if created else 200, turn_access.redact([turn], request.user)[0])


@router.get("/turns/", response=list[TurnOut])
@gate("member", "session-acl", "turn-content")  # session turns by chat ACL; redacted
def list_turns(
    request: HttpRequest,
    agent: str | None = None,
    status: str | None = None,
    limit: int = 100,
    huddle: str | None = None,
    parent_turn: uuid.UUID | None = None,
    before: dt.datetime | None = None,
    since: dt.datetime | None = None,
    runner: str | None = None,
):
    """Turns the caller may see, newest first (at most `limit`, capped at 200; page back with
    `before`). Everyone who sees a turn sees that it ran; its prompt and result are blanked
    (`content_hidden`) unless the caller may read its log. A person's private chat with an
    agent is listed only to the chat's own people and to that agent's own login, which sees
    each turn content-blanked, with `content_hidden_reason` naming where it reads the words."""
    # Paging: the list is newest first and clamped to 200, so a window longer than
    # 200 turns is read by passing the last row's `created_at` back as `?before=`.
    # `?since=` bounds the window from below; `?runner=` (a runner's name) keeps the
    # turns that runner claimed — what a box's occupancy is measured from.
    # `?agent=` names one agent, so the list cannot mix organisations: read it
    # within that agent's tenant tree and need no pin (fleet surveys — Ada's
    # `conduct`, `canopy agent health` — ask this per agent, unpinned). Without
    # it the read rule applies (`visible_turns_qs`).
    pinned = getattr(request, "workspace_slug", None)
    qs = None if (agent and not pinned) else visible_turns_qs(request, own_chats=True)
    if agent:
        # Resolve the TARGET before filtering. The tenant filter below would
        # otherwise express a permission denial as an empty list — 200 [] — which
        # is indistinguishable from "this agent has never run", while the sibling
        # route /api/agents/<slug>/tasks/ answers the same denial with 404.
        #
        # That divergence is load-bearing, not cosmetic: agents legitimately hold
        # different permission sets, so a fleet survey routinely asks about agents
        # it cannot see, and every one of them read back as healthy-and-idle. Ada's
        # `conduct` reads this endpoint per agent to spot stuck turns.
        # (`agent_health` is incidentally safe — it resolves /api/agents/<slug>/
        # first, which already 404s.)
        #
        # 404 rather than 403, and the same 404 for a typo, so the endpoint cannot
        # be used to enumerate which tenants' agents exist (see agent_for_read).
        target = agent_for_read(request, agent)
        if qs is None:
            qs = visible_turns_qs(
                request, slugs=wsvc.tree_scope(request.user, target.workspace_id), own_chats=True)
        # An email or Slack thread targets a SESSION, not the agent (enqueue_turn
        # converts it — the XOR check constraint allows only one), so the agent
        # sits on `chat_session.agent`. Filtering on `agent` alone would drop every
        # one of them: `?agent=ace` would list no ACE email turn, for every
        # caller.
        qs = qs.filter(agent_turns_q(target))
    if status:
        qs = qs.filter(status__in=status.split(","))
    # A huddle's turns (canopy `huddle`): its anchor and every round carry
    # `origin_ref.huddle`; a round's `parent_turn` is the anchor.
    if huddle:
        qs = qs.filter(origin_ref__huddle=huddle)
    if parent_turn:
        qs = qs.filter(parent_turn_id=parent_turn)
    if before:
        qs = qs.filter(created_at__lt=before)
    if since:
        qs = qs.filter(created_at__gte=since)
    if runner:
        qs = qs.filter(claimed_by__name=runner)
    limit = max(1, min(limit, 200))  # clamp; default 100 keeps existing callers unchanged
    from . import turn_access

    # Everyone sees THAT a turn ran; its prompt is a log (turn_access).
    return turn_access.redact(list(qs[:limit]), request.user)  # filter BEFORE slicing


@router.get("/sessions", response=list[EmdashSessionOut])
@gate("member", "session-acl")
def list_sessions(request: HttpRequest):
    """Open emdash sessions the caller can see — across their workspaces, live runners
    only, newest-first. Drives the phone's Open Sessions list."""
    from apps.embedding import delegation

    rows = session_sync.list_visible_sessions(request.user, wsvc.request_workspace_slugs(request))
    offered = delegation.offered_for(request)
    if offered is None:
        return rows
    slugs = set(Agent.objects.filter(pk__in=offered).values_list("slug", flat=True))
    return [r for r in rows if r.agent in slugs]


@router.get("/turns/{turn_id}", response=TurnOut)
@gate("member", "session-acl", "turn-content")  # redacted unless turn-content
def get_turn(request: HttpRequest, turn_id: uuid.UUID):
    from . import turn_access

    return turn_access.redact([turn_or_404(request, turn_id, own_chat_ok=True)], request.user)[0]


@router.get("/turns/{turn_id}/latency", response=dict,
            summary="How long this turn took, hop by hop")
@gate("member", "session-acl")
def get_turn_latency(request: HttpRequest, turn_id: uuid.UUID):
    """This turn's reply-latency trace (`harness.latency`): when the site received the
    message, when canopy queued it, the runner claimed it and delivered it, the agent's
    first words and hand-back, and when the site took the reply. Times only, no words."""
    return latency.trace(turn_or_404(request, turn_id))


@router.get("/latency/contact", response=dict,
            summary="Reply latency of contact turns: p50/p95 per hop, and the budget")
@gate("member", "session-acl")
def contact_latency(request: HttpRequest, hours: int = 24, recent: int = 10):
    """Contact turns (a person writing in over a host site) the caller can see, finished
    in the last `hours`: p50/p95/max of every hop, overall and per runner kind and
    warm/cold, the budget they are held to, and the `recent` newest traces."""
    hours = min(max(hours, 1), 24 * 30)
    turns = latency.contact_turns(since=timezone.now() - dt.timedelta(hours=hours),
                                  base=visible_turns_qs(request))
    traces = latency.traces_for(turns)
    return {
        "hours": hours,
        "budget": {"p95_seconds": latency.BUDGET_P95_SECONDS, "applies_to": "warm",
                   "min_sample": latency.BUDGET_MIN_SAMPLE},
        "groups": latency.aggregate(traces),
        "recent": traces[: min(max(recent, 0), 100)],
    }


@router.get("/turns/{turn_id}/caller-context", response=CallerContextOut,
            summary="Who asked for this turn, and what canopy knows about them")
@gate("turn-content")
def get_turn_caller_context(request: HttpRequest, turn_id: uuid.UUID):
    """The caller envelope for one turn: the asker, how sure canopy is (for THIS
    message), their relationship to the agent, and the contact profile canopy
    holds. The same document the claiming runner receives."""
    # Same gate as every turn route. The contact profile is no wider than
    # /api/contacts/, which any member of the tenant can already read.
    from .caller_context import build

    return {"envelope": build(caller_context_turn_or_404(request, turn_id), reader_user=request.user)}


@router.post("/turns/{turn_id}/events", response=TurnEventCountOut)
@gate("runner", "agent.work", "session-acl", kind="turn")  # claimed: owner; unclaimed: agent.work / chat write
def append_turn_events(request: HttpRequest, turn_id: uuid.UUID, payload: TurnEventsIn):
    turn = reporting_turn_or_404(request, turn_id)
    for event in payload.events:
        if event.kind not in ALLOWED_EVENT_KINDS:
            raise HttpError(422, f"unknown event kind '{event.kind}'")
    count = ledger.append_events(turn, [e.dict() for e in payload.events])
    from . import owner_ask

    for event in payload.events:
        if event.kind == owner_ask.EVENT:
            owner_ask.record(turn, (event.payload or {}).get("line"))
    return {"count": count}


def _running_turn_or_404(request: HttpRequest, turn_id: uuid.UUID) -> Turn:
    """A turn the caller reports on (`reporting_turn_or_404`) that is still running."""
    turn = reporting_turn_or_404(request, turn_id)
    if turn.status not in (Turn.CLAIMED, Turn.RUNNING):
        raise ProblemError(409, "Turn not running", detail=f"status={turn.status}")
    return turn


@router.get("/turns/{turn_id}/page-brief", response=PageBriefOut)
@gate("runner")
def get_turn_page_brief(request: HttpRequest, turn_id: uuid.UUID, poll: bool = False):
    """A LEAN page turn's opening context, for the runner to add to its session's system prompt:
    the conversation's page and the site's tools, exactly as `current_page` and
    `site_tools` would answer this turn — through the gateway, as the person who sent,
    under their own act-as-you permission. Only for the box running the turn, only while it
    runs, and only for a turn whose agent asked for lean page turns (`page_lean:`)."""
    from apps.agents import published_profiles  # noqa: PLC0415 — the interface reads models, loaded with a call
    from . import page_brief  # noqa: PLC0415 — reads the gateway, loaded with a call

    turn = _running_turn_or_404(request, turn_id)
    if not published_profiles.lean_page_turn(turn):
        return {"refused": "not_a_lean_page_turn"}
    out = page_brief.build(turn, poll=poll)
    if out.get("waiting"):
        # The person is being asked for their passkey: the runner asks again (`poll`)
        # until they confirm or the turn's wait is over. Only the outcome is logged.
        return out
    # On the turn's own ledger: which site and how many tools, never what came back.
    ledger.append_events(turn, [{"kind": "lifecycle", "payload": {
        **({"waited": True} if poll else {}),
        "event": "page_brief", "site": out["site"], "tools": out["tools"],
        **({"refused": out["refused"][:200]} if out["refused"] else {})}}])
    return out


@router.post("/turns/{turn_id}/live-text", response=LiveTextOut)
@gate("runner", kind="turn")
def post_turn_live_text(request: HttpRequest, turn_id: uuid.UUID, payload: LiveTextIn):
    """The reply the agent is writing right now, whole so far, for the people watching its
    chat: fanned out to the conversation's socket as `chat.live_text` and never stored. The
    stored reply arrives as it always has and takes its place. A sensitive conversation's
    words never stream."""
    from apps.realtime import groups  # noqa: PLC0415 — realtime imports harness

    turn = _running_turn_or_404(request, turn_id)
    if not turn.chat_session_id or sensitivity.is_sensitive(turn):
        return {"sent": False}
    groups.publish(groups.session_group(turn.chat_session_id), {
        "type": "chat.live_text", "turn_id": str(turn.pk),
        "message": payload.message, "text": payload.text})
    return {"sent": True}


@router.get("/turns/{turn_id}/events", response=TurnEventsOut)
@gate("turn-content")
def read_turn_events(request: HttpRequest, turn_id: uuid.UUID, after: int = 0):
    # A sensitive turn's ledger is stored as metadata only (no words, no results), so
    # it reads as a log: troubleshooting needs it, and it holds nothing to protect.
    turn = turn_or_404(request, turn_id, own_chat_ok=True)
    if sensitivity.is_sensitive(turn):
        if not turn_access.can_read_turn_log(request.user, turn):
            raise HttpError(404, "turn not found")
    else:
        turn = turn_content_or_404(request, turn_id)
    events = turn.events.filter(seq__gt=after).order_by("seq")[:500]
    return {"events": list(events)}


@router.post("/turns/{turn_id}/transcript", response=TranscriptAppendOut)
@gate("runner", "agent.work", "session-acl", kind="turn")
def append_turn_transcript(request: HttpRequest, turn_id: uuid.UUID, payload: TranscriptAppendIn):
    """Ingest a batch of raw `claude -p` JSONL lines onto a turn's retained
    transcript. Same tenancy gate as every other turn route (_turn_or_404) —
    deliberately not a bespoke check; a transcript is more sensitive than a
    turn's status, and a second gate is exactly how the session-turn tenancy
    leak happened.

    Appending to an already-terminal turn is allowed by design: a runner may
    flush its last batch after finishing (services.append_transcript has no
    status check either).

    `batch_id`, if given, dedups a retry of the immediately-preceding batch
    (F5). The per-turn size ceiling (F2) is enforced inside
    `services.append_transcript` itself, never here — crossing it drops the
    batch's content and writes a marker rather than 4xx-ing, because a
    turn's transcript getting long is not a reason to fail a live run;
    `truncated` in the response tells the caller that happened.
    """
    turn = reporting_turn_or_404(request, turn_id)
    total_bytes = sum(len(line.encode("utf-8")) for line in payload.lines)
    if total_bytes > TRANSCRIPT_APPEND_MAX_BYTES:
        raise HttpError(
            422,
            f"transcript batch too large ({total_bytes} bytes; "
            f"limit is {TRANSCRIPT_APPEND_MAX_BYTES} bytes per request)",
        )
    transcript = ledger.append_transcript(turn, payload.lines, batch_id=payload.batch_id)
    return {
        "line_count": transcript.line_count,
        "bytes_raw": transcript.bytes_raw,
        "truncated": transcript.truncated,
    }


@router.get(
    "/turns/{turn_id}/messages", response=TurnMessagesOut,
    summary="A turn's transcript as readable messages",
)
@gate("turn-content")
def read_turn_messages(request: HttpRequest, turn_id: uuid.UUID, after: int = Query(-1, ge=-1, le=1_000_000)):
    """The turn's retained transcript parsed into messages (user, assistant,
    tool use, tool result), with secrets scrubbed. Bounded: `truncated` is true
    when the view stopped early; read on with `after`, the last `turn_index` you have. Empty for a turn that kept no transcript:
    `note` then says so, and names the session to read instead if you may open it."""
    # Same gate as the raw route below — a transcript is a LOG
    # (turn_access.can_read_turn_content). Parsing is bounded
    # (services.TRANSCRIPT_VIEW_MAX_MESSAGES) and reads the blob incrementally.
    turn = turn_content_or_404(request, turn_id)
    messages, truncated = ledger.transcript_messages(turn, after=after)
    return {"messages": messages, "truncated": truncated,
            "note": "" if messages or after >= 0 else ledger.no_messages_note(turn, request.user)}


@router.get("/turns/{turn_id}/transcript", summary="Raw retained JSONL for a turn")
@gate("turn-content")
def read_turn_transcript(request: HttpRequest, turn_id: uuid.UUID):
    """The byte-for-byte raw transcript, streamed as plain JSONL bytes (as a tool, its first lines
    when it is long: `read_turn_messages` has all of what was said, in pages) — a
    turn with nothing ever appended reads as an empty 200, not a 404;
    absence of a transcript is not absence of a turn. No `response=` schema
    is declared so Ninja returns this StreamingHttpResponse verbatim instead
    of trying to serialize it (mirrors apps/canopy_sessions.api's plain
    HttpResponse for attachment_content).

    Streams `services.iter_transcript`, which inflates the stored gzip
    INCREMENTALLY in bounded chunks rather than decompressing the whole blob
    into memory at once (the sibling
    `/events` route caps at 500 rows for the same underlying reason).

    A PRIOR version of this fix instead served the still-gzipped bytes
    directly with `Content-Encoding: gzip`, betting the HTTP client would
    inflate transparently — a follow-up review empirically falsified that:
    `curl --compressed` and `httpx` both return only the FIRST gzip member
    of the multi-member on-disk format, silently truncating the
    transcript with a 200 and no error, and this repo's own runner client
    (`runner/canopy_runner`, `urllib.request`) does no content-decoding at
    all — it would have treated raw gzip bytes as JSONL. Streaming plaintext
    here removes that wire-format gamble: every caller gets exactly the
    bytes `services.read_transcript` would return, with none of its
    all-at-once memory cost.
    """
    turn = turn_content_or_404(request, turn_id)
    return StreamingHttpResponse(
        streaming.chunks(request, ledger.iter_transcript(turn)), content_type="application/x-ndjson"
    )


@router.post("/turns/{turn_id}/start", response=TurnOut)
@gate("runner", "agent.work", "session-acl", kind="turn")
def start_turn(request: HttpRequest, turn_id: uuid.UUID, payload: TurnStartIn):
    claim = payload.claimed_at
    try:
        turn = reporting_turn_or_404(request, turn_id)
        if turn.status not in (Turn.CLAIMED, Turn.RUNNING):
            raise ProblemError(409, "Turn not startable", detail=f"status={turn.status}")
        turn = services.mark_running(turn, session_id=payload.session_id, claimed_at=claim)
        if claim is not None and (turn.status != Turn.RUNNING or turn.claimed_at != claim):
            raise ProblemError(409, "Turn not startable", detail="this start is for an earlier claim of the turn")
        return turn
    except HttpError:
        # Queued again, the turn has no box: the claim it names says whose report this is.
        late = _delivered_late(request, turn_id, claim) if claim is not None else None
        if late is None:
            raise
        return late


def _delivered_late(request: HttpRequest, turn_id: uuid.UUID, claimed_at) -> Turn | None:
    """The message `riders.delivered_late` took out of the queue again, or None. Only for the box that made that
    claim: its own token, or its owner; never a host site acting for a visitor."""
    turn = Turn.objects.filter(pk=turn_id, status=Turn.QUEUED).first()
    made = riders.late_claim(turn, claimed_at) if turn is not None else None
    token = getattr(request, "runner_token", None)
    if (made is None or delegation.offered_for(request) is not None
            or not Runner.objects.filter(pk=made["runner"], owner_id=request.user.pk).exists()
            or (token is not None and str(token.runner_id) != made["runner"])):
        return None
    return turn if riders.delivered_late(turn, claimed_at) else None


@router.post("/turns/{turn_id}/finish", response=TurnOut)
@gate("runner", "agent.work", "session-acl", kind="turn")  # a LOCAL turn: its initiator only
def finish_turn(request: HttpRequest, turn_id: uuid.UUID, payload: TurnFinishIn):
    from . import runner_protocol

    turn = reporting_turn_or_404(request, turn_id)
    try:
        return runner_protocol.finish(turn, payload)
    except runner_protocol.ProtocolError as exc:
        if exc.status == 422:
            raise HttpError(422, exc.detail) from exc
        raise ProblemError(exc.status, exc.title, detail=exc.detail) from exc


@router.post("/turns/{turn_id}/capped", response=TurnOut)
@gate("runner", kind="turn")  # the box that claimed it
def capped_turn(request: HttpRequest, turn_id: uuid.UUID, payload: TurnCappedIn):
    """A laptop turn reads DONE once its session exists; when the usage cap then answered
    that session before the agent did anything, its runner (paused for the cap first)
    asks for the turn to be queued again so another runner does the work. Idempotent:
    the same `attempt` reported twice is one requeue. 409 when it may not be queued
    again (see `services.requeue_capped_session`)."""
    turn = reporting_turn_or_404(request, turn_id)
    if (services.requeue_capped_session(turn, attempt=payload.attempt, note=payload.note)
            or services.capped_before(turn) == payload.attempt):
        turn.refresh_from_db()
        return turn
    raise ProblemError(409, "Turn not requeued",
                       detail="only a recently finished agent turn of a paused runner, once")


def _abortable_turn_or_404(request: HttpRequest, turn_id: uuid.UUID) -> Turn:
    """A turn the caller may abort: its own agent's login (the agent stopping
    itself), an editor of that agent, or whoever may report on it (the box that
    claimed it). Uniform 404 otherwise. Never a host site acting for a visitor."""
    if delegation.offered_for(request) is None:
        turn = (Turn.objects.select_related("agent", "chat_session__agent", "claimed_by")
                .filter(pk=turn_id).first())
        agent = turn_agent(turn) if turn is not None else None
        if agent is not None and (agent.is_own_login(request.user)
                                  or perms.can(request.user, agent.workspace_id, perms.AGENT_WORK)):
            return turn
    return reporting_turn_or_404(request, turn_id)


@router.post("/turns/{turn_id}/abort", response=TurnOut)
# its own agent's login, an editor of its agent, or the box that claimed it
@gate("agent-login", "agent.work", "runner", kind="turn")
def abort_turn(request: HttpRequest, turn_id: uuid.UUID, payload: TurnAbortIn):
    """End a turn FAILED because it cannot do its work — a tool failed on
    credentials, say. Canopy then raises it as a failure (investigation, alert,
    debugger turn) and tells a box still running it to stop. Idempotent on a
    turn already failed; a turn that ended some other way is a 409.
    `canopy turn abort` and the canopy plugin's credential guard call this."""
    turn = _abortable_turn_or_404(request, turn_id)
    by = getattr(request.user, "email", "") or ""
    try:
        return turn_abort.abort(turn, reason=payload.reason, tool=payload.tool, by=by)
    except turn_abort.NotAbortable as exc:
        raise ProblemError(409, "Turn not abortable", detail=str(exc)) from exc


def _cancel_refusal(user, turn: Turn) -> str:
    """Why `user` may not cancel `turn`, or "" when they may.

    Same tier as the enqueue that produced it: an AGENT turn is the author
    tier, so a viewer who cannot dispatch one may not withdraw one either.

    The session carve-out is STRUCTURAL rather than a condition spelled out
    here — `turn_targets_agent_xor_project_xor_session` makes a session turn
    carry `agent=NULL` and derive its agent through `chat_session`, so the agent
    branch cannot see one. That is the right outcome: a viewer may chat, so a
    viewer must be able to take back a misfired send, which is the misfire
    case the phone composer exists for. Project turns likewise have no agent."""
    if turn.agent_id:
        if not perms.can(user, turn.agent.workspace_id, perms.AGENT_WORK):
            return "running a turn for this agent requires the editor or owner role"
    elif turn.initiator_user_id != user.pk:
        # Not your own send: a chat turn needs write access to that chat (a
        # viewer participant may not withdraw someone else's message), and a
        # project turn the same tier that enqueued it.
        if turn.chat_session_id:
            from apps.canopy_sessions import access as session_access

            if not session_access.can_write(user, turn.chat_session):
                return "you can only cancel your own send in this chat"
        elif not perms.can(user, turn.workspace_id, perms.AGENT_WORK):
            return "cancelling a turn requires the editor role or above"
    return ""


@router.post("/turns/{turn_id}/cancel", response=TurnOut)
# agent/project: agent.work; chat: write access, or your own send
@gate("agent.work", "session-acl", "self", kind="turn")
def cancel_turn(request: HttpRequest, turn_id: uuid.UUID):
    """Cancel a QUEUED turn that has not started — the misfire case the phone
    composer needs (dispatch the wrong command, take it back before a runner
    claims it). Finishes it CANCELLED with a cancelled note. A run canopy cut off to move its
    session is over, but its work is not: cancelling it ends that, unless it has started again.

    QUEUED only. A claimed/running turn is already executing in an emdash session;
    stopping that is a different, racier operation (the runner owns the lease) —
    see `services.cancel_turn`, which signals the runner instead and is
    deliberately not wired to this route yet.
    """
    turn = turn_or_404(request, turn_id)
    if turn.agent_id:
        agent_for_read(request, turn.agent.slug)  # a non-member gets a 404, never a 403
    if refusal := _cancel_refusal(request.user, turn):
        raise HttpError(403, refusal)
    if turn.status in Turn.TERMINAL:
        if services.cut_off_for_move(turn):
            from apps.canopy_sessions import person_wrote  # noqa: PLC0415 — canopy_sessions imports harness
            from apps.canopy_sessions.control import person_name  # noqa: PLC0415 — as above

            # Its work is on its way to another machine, to be carried on there: that is what they cancel.
            person_wrote.end_cut_off(turn, by=person_name(request.user))
        return turn  # idempotent
    cancelled = services.cancel_queued_turn(turn)
    if cancelled is None:
        raise ProblemError(
            409, "Turn not cancelable",
            detail=f"status={turn.status}; only a queued turn can be cancelled",
        )
    return cancelled


# --------------------------------------------------------------------------------------
# AgentSchedule — the runner-facing half. The supervisor's CRUD lives in api_schedules.py;
# these two routes are what the laptop daemon actually calls: sync, then report a due slot.
# --------------------------------------------------------------------------------------
