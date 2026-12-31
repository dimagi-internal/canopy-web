"""Reading sessions: the list, search, one session and its transcript, live streaming."""
from __future__ import annotations

import base64
import datetime as dt
import uuid
from typing import Literal

from django.db.models import Q
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from ninja.errors import HttpError

from apps.agents import context_views, session_context, turn_context
from apps.agents.credentials import delegations
from apps.api.errors import ProblemError, refusals
from apps.api.pagination import clamp_limit
from apps.api.route_gates import gate
from apps.embedding import delegation
from apps.harness import dispatch_approval, sensitivity, turn_access, whose_machine
from apps.harness.models import Turn
from apps.tokens import kinds
from apps.workspaces import services as wsvc

from . import (
    access,
    audience,
    exports,
    feed,
    filing,
    housekeeping,
    ownership,
    serializers,
    session_state,
    slash_commands,
    staleness,
    status_feed,
    transcript_ingest,
    transcript_read,
    transfer_requests,
)
from . import closed_parent, join_requests, seen
from .schemas import (
    AskedSessionPageOut,
    SlashCommandOut,
    BackfillStateOut,
    HumanInputPageOut,
    MessageOut,
    MessagePageOut,
    SessionContextsOut,
    SessionDetailOut,
    SessionExportOut,
    SessionInfoOut,
    SessionOut,
    SessionSearchPageOut,
    StreamStateOut,
    TurnRanAsOut,
)
# The one session router and the helpers its routes share; api.py imports this
# module after defining them.
from .api import (
    LineageFilter,
    SessionState,
    _aware,
    _filtered_sessions,
    _session_by_key_or_404,
    _session_or_404,
    me_router,
    router,
)
from .models import Session
from .session_row import (
    is_brain_only,
    mark_brain_only,
    mark_transferable,
    mark_people_in,
    mark_started_by_you,
    started_by,
    mark_writable,
    prime_agents,
    prime_runners,
    prime_tails,
    session_out,
    slim_for_list,
)

#: Published operationIds keep this app's label (apps/api/api.py `_app_label`): an
#: operationId is an MCP tool name and a `generated.ts` key.
OPERATION_LABEL = "canopy_sessions"


@router.get("/", response={200: list[SessionOut], **refusals(422)},
            summary="List sessions (web + runner-discovered)")
@gate("session-acl")  # readable_sessions
def list_sessions(
    request: HttpRequest, state: SessionState = "active", limit: int = 200,
    source: str = "", opp_slug: str = "", opp_run_id: str = "",
    origin_key: str = "", embed_app: str = "",
    resource: str = "", page_path: str = "", reply: bool = False,
    session_key: str = "", q: str = "", repo: str = "", branch: str = "", pr: str = "",
    since: dt.datetime | None = None, until: dt.datetime | None = None, runner: str = "",
    of_user: int | None = None, slack_channel: str = "",
    parent_session: uuid.UUID | None = None, parent_turn: uuid.UUID | None = None,
    ownership: Literal["managed", "handoff", "own", "none"] | None = None, handoff_to: str = "",
    reap_state: Literal["reaped", "needs_judgment", "settled", "none"] | None = None,
    orphaned: bool | None = None, handoff_stale: bool | None = None, agent: str = "",
):
    """The sessions you can see: waiting on you first, then running, then most
    recent activity — at most `limit` (≤ 500) of them, with no paging.

    Filters: `q` (title or session_key contains), `repo` (the repo it ran in or
    worked on — a name or owner/name), `branch` (any branch its transcript saw),
    `pr` (a PR it created or asked to merge — N, owner/name#N or a URL),
    `since` / `until` (last activity in [since, until)), `runner` (the runner it
    is on, by id or name — `?runner=<name>&state=active` is every open session on
    a box, what `POST /transfer-all` moves; on a box that stopped responding, what its
    last report named), `of_user` (one person's own sessions,
    by canopy user id: the chats they started and the runner sessions on their own
    boxes — how a coach lists the sessions of someone who let it review them),
    `slack_channel` (a Slack channel id: the sessions that live in it — how an agent
    an admin gave that channel to lists what it may review). `agent` (an agent's slug: its
    sessions — what the agent's Overview lists as recent work). To reach EVERY session
    rather than the newest 500, walk `GET /api/canopy-sessions/search` instead.
    A `pr` in none of its three forms is a 422.

    Lineage and ownership: `parent_session` / `parent_turn` (its children), `ownership`
    (`managed`, `handoff`, `own` for work canopy itself started, or `none`), `handoff_to=me` (handed to you; or an email),
    `reap_state` (`reaped`, `needs_judgment`, `settled`, `none`; with it, `since` / `until`
    window when that was decided), `orphaned=true` (managed, open, its parent turn over, and
    gone quiet without reporting back: no turn in flight, no activity for
    `SESSION_ORPHAN_TTL`), and `handoff_stale=true` (a handoff open past
    `SESSION_HANDOFF_STALE`, untouched).
    """
    # The ONE list: every session the caller can see in their workspaces — their
    # own web sessions UNION any session that has a RunnerBinding
    # (runner-discovered or live). Deduped, running-first, then newest.
    #
    # `state` gives that list an END. Two rules combine into "archived":
    #   - WRITTEN: status == archived (the runner saw the emdash task archived, or
    #     a human called /archive). Durable.
    #   - DERIVED: a RUNNER-origin session whose binding has not been seen within
    #     SESSION_STALE_AFTER. Computed here, never stored, so it reverses itself
    #     the moment the task is reported again. Web sessions are exempt — they
    #     have no runner to be seen by, so only an explicit archive ends them.
    with access.read_once():  # a read: the caller's rule is built once for the list and its marks
        rows = _filtered_sessions(
            request, state=state, source=source, opp_slug=opp_slug, opp_run_id=opp_run_id,
            origin_key=origin_key, embed_app=embed_app, resource=resource,
            page_path=page_path, session_key=session_key, q=q, repo=repo,
            branch=branch, pr=pr, since=since, until=until, runner=runner, of_user=of_user,
            slack_channel=slack_channel, agent=agent,
            lineage=LineageFilter(parent_session=parent_session, parent_turn=parent_turn,
                                  ownership=ownership or "", handoff_to=handoff_to,
                                  reap_state=reap_state or "", orphaned=orphaned,
                                  handoff_stale=handoff_stale), ranked=True,
        ).order_by("-created_at")
        return _rows_out(_ranked(_read(rows, reply=reply))[: clamp_limit(limit)], request.user, reply=reply)


def _read(rows, *, reply: bool) -> list:
    """The list's queryset read, its rows not yet ranked."""
    return list(slim_for_list(rows, reply=reply, related=False))


def _ranked(rows) -> list:
    """The rows `_read` gave, put in the list's order, not yet built into `SessionOut`s.

    Waiting first, then running, then genuinely-most-recent: last_activity_at,
    not created_at, under which a dead repo and a live one "created" in the
    same report sweep interleave arbitrarily. The client can re-group by
    project — this is the default order.

    `waiting_on_you` outranks both because activity ordering actively BURIES
    it: a session stops writing the moment it asks, so the longer somebody has
    been kept waiting the further down it sinks, and the row you can actually
    do something about ends up below a dozen you cannot. Same trap the runner
    side avoids by reading the question for every session rather than the top
    K — this is that trap one layer up.

    The caller clamps AFTER this sort, never as a queryset slice: the queryset is
    ordered by -created_at, so slicing it could drop the running session this sort
    exists to float. It clamps BEFORE `_rows_out`, so a row cut by `limit` is never
    built, marked or validated."""
    # Every row says which mode drove it — the list shows it on each card, so an
    # auto session that just ran and a manual one waiting on you can be told apart.
    # Ranked on what the order needs (the open turns, the runners, the last message where no runner
    # reports activity), each read once for the lot, by id, whichever organisation a row is of; the
    # opening, the tails, the agents, the first turn, the newest runner, the last reply and who may do what in
    # it (`_marked`: none of it moves a row) are read in `_rows_out` for the clamped page only.
    rows = session_state.prime_working_runners(session_state.prime_state(
        transcript_read.prime_last_message(prime_runners(rows))))
    for s in rows:
        s._rank = _session_order(s)
    rows.sort(key=lambda s: s._rank)
    return rows


def _rows_out(rows, viewer, *, reply: bool) -> list[dict]:
    """`session_out` for an already ranked and clamped page."""
    rows = _marked(prime_agents(rows), viewer)
    if reply:
        # The feed's verdict asks, per row, whether you may act in it: read once here.
        rows = mark_writable(prime_tails(rows), viewer)
    rows = transcript_read.prime_page(rows, reply=reply, viewer=viewer)
    return [session_out(s, reply=reply, viewer=viewer) for s in mark_transferable(rows, viewer)]


def _session_order(s) -> tuple:
    """Where a session goes in the list, read before its row is built: the same three answers
    `session_out` gives for `waiting_on_you`, `running` and `last_activity_at`."""
    binding = getattr(s, "runner_binding", None)
    running = session_state.turn_in_flight(s, binding) or session_state.engine_running(binding)
    return (serializers.pending_menu(s) is None, not running,
            -(transcript_read.last_activity_at(s, binding).timestamp()))


def _marked(rows, viewer) -> list:
    """A page of `_filtered_sessions` told, once for the page, who is in each, who started it,
    whether `viewer` reads it only through the brain, and so whether they read it at all without
    it (`access.mark_listed_readable`: the write and move checks then skip the rule)."""
    rows = mark_brain_only(mark_started_by_you(mark_people_in(rows, viewer), viewer), viewer)
    return access.mark_listed_readable(viewer, rows)


@me_router.get("/sessions/", response=list[SessionOut], summary="Your sessions, across every workspace you are in")
@gate("session-acl")  # the same list per organisation (wsvc.each_organisation)
def list_my_sessions(request: HttpRequest, state: SessionState = "active", limit: int = 200, reply: bool = False,
                     q: str = ""):
    """The session list (`GET /api/canopy-sessions/`) as a user-level view:
    each organisation you are in is read on its own and every row carries its
    workspace, so a page off any one workspace (Supervisor, the IDE) needs one
    call. Same order — waiting on you, then running, then newest — and the same
    `state`, `reply`, `q` and `limit` (≤ 500)."""
    def read():
        # Most of a person's organisations hold no open session, and the rule for one costs as much to
        # build, plan and compile when it matches nothing. So ask first whether there is anything to judge.
        held = Session.objects.filter(access.tenant_q(request.user, wsvc.request_workspace_slugs(request)))
        if not (held.filter(status=Session.ACTIVE) if state == "active" else held).exists():
            return []
        return _read(_filtered_sessions(request, state=state, q=q, lineage=LineageFilter(), ranked=True)
                     .order_by("-created_at"), reply=reply)

    with access.read_once():  # a read: the caller's rule is built once, not per organisation
        # Each organisation read on its own, then the lot ranked once and clamped, and only then
        # built: a row `limit` cuts is never serialised. By id: a guest's app conversations pass the
        # tenant gate of every organisation read, and one session is one row.
        rows = {s.pk: s for s in wsvc.each_organisation(request, read)}
        return _rows_out(_ranked(rows.values())[: clamp_limit(limit)], request.user, reply=reply)


def _encode_cursor(activity: dt.datetime, session_id: uuid.UUID) -> str:
    raw = f"{activity.isoformat()}|{session_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[dt.datetime, uuid.UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        when, sid = raw.split("|", 1)
        return _aware(dt.datetime.fromisoformat(when)), uuid.UUID(sid)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HttpError(422, "cursor is not one this endpoint issued; start again without it") from exc


@router.get("/asked-review/messages", response=AskedSessionPageOut,
            summary="Read the one session this conversation was asked to review")
@gate("caller-token")  # the live ask names it; readable_sessions, held to turn_reach
def read_asked_session(request: HttpRequest, before: int | None = None,
                       limit: int = transcript_read.SCROLLBACK_PAGE_DEFAULT):
    """For a turn in a chat opened by asking an agent to review one session: that session's
    messages, one backward page at a time, newest first (`before`: a `turn_index`). It takes no
    session id. Not found when the ask was withdrawn or ran out, the session is sensitive, or
    the request is anything else."""
    # Only the caller token of the turn itself: its credential names the turn, and neither a
    # person nor the agent's login may read through here.
    cred = getattr(request, "auth_credential", None) or {}
    turn = None
    if kinds.kind_of(cred) is kinds.KINDS[kinds.CALLER_TOKEN] and cred.get("turn_id"):
        turn = Turn.objects.select_related("chat_session").filter(pk=cred["turn_id"]).first()
    conversation = access.turn_conversation(turn) if turn is not None else None
    ask = (access.live_review_ask(conversation.pk, user_id=turn.initiator_user_id)
           if access.is_review_conversation(conversation) else None)
    session = (access.readable_sessions(request.user).filter(pk=ask.session_id).first()
               if ask is not None else None)
    if session is None or session.content_deleted_at is not None or sensitivity.is_sensitive(session):
        raise Http404("no session is asked about in this conversation")
    limit = clamp_limit(limit)
    if before is None:
        rows, has_more, _oldest = transcript_read.tail_messages(session, limit)
    else:
        rows, has_more = transcript_read.messages_before(session, before=before, limit=limit)
    rows = _read_window(request, session, rows)
    return {"session_id": session.pk, "messages": [MessageOut.from_orm(m) for m in rows],
            "has_more_before": has_more}


@router.get("/search", response={200: SessionSearchPageOut, **refusals(422)},
            summary="Page through every session (cursor)")
@gate("session-acl")  # readable_sessions, via the list's _filtered_sessions
def search_sessions(
    request: HttpRequest, cursor: str = "", limit: int = 100, state: SessionState = "all",
    q: str = "", repo: str = "", since: dt.datetime | None = None,
    until: dt.datetime | None = None, source: str = "", origin_key: str = "",
    embed_app: str = "", session_key: str = "", branch: str = "", pr: str = "",
):
    """Every session you can see, newest last activity first, `limit` (≤ 500)
    at a time — the whole history, not just the newest 500.

    Pass the response's `next_cursor` back as `cursor` (with the same filters)
    for the next page (any other cursor is a 422); it is null when the walk is done. Ordered by
    (last activity, id), descending, so the order is total and stable. `state`
    defaults to `all`. Filters: `q` (title or session_key contains), `repo` (the
    repo it ran in or worked on), `branch`, `pr` (as on the list), `since` /
    `until` (last activity in [since, until), ISO-8601, UTC when no zone is given).

    A session that does something mid-walk moves to the front and can be
    missed by a walk already past it; pass `until` = the time the walk started
    to freeze the set. Same visibility rule as the list and `GET /{id}`.
    """
    with access.read_once():  # a read: the caller's rule is built once for the page and its marks
        return _search_page(request, cursor=cursor, limit=limit, state=state, q=q, repo=repo, since=since,
                            until=until, source=source, origin_key=origin_key, embed_app=embed_app,
                            session_key=session_key, branch=branch, pr=pr)


def _search_page(request, *, cursor, limit, state, q, repo, since, until, source, origin_key, embed_app,
                 session_key, branch, pr):
    rows = _filtered_sessions(
        request, state=state, source=source, origin_key=origin_key,
        embed_app=embed_app, session_key=session_key, q=q, repo=repo,
        branch=branch, pr=pr, since=since, until=until,
    )
    if cursor:
        at, sid = _decode_cursor(cursor)
        rows = rows.filter(Q(_activity__lt=at) | Q(_activity=at, id__lt=sid))
    limit = clamp_limit(limit)
    rows = session_state.with_state(
        transcript_read.with_driving_turn(slim_for_list(rows.order_by("-_activity", "-id"))))
    page = list(rows[: limit + 1])
    more = len(page) > limit
    page = page[:limit]
    return {
        "sessions": [session_out(s, viewer=request.user)
                     for s in session_state.prime_working_runners(
                         mark_transferable(_marked(page, request.user), request.user))],
        "next_cursor": _encode_cursor(page[-1]._activity, page[-1].id) if more else None,
    }


def _read_window(request: HttpRequest, session, rows) -> list:
    # The one read pipeline (`transcript_read.readable_window`), as the socket
    # snapshot runs it: a sensitive conversation reads back only for its own
    # people on its chat surfaces, and a site's widget gets no tool rows.
    return transcript_read.readable_window(
        session, rows, user=request.user,
        chat_surface=sensitivity.request_is_chat_surface(request),
        widget=delegation.acting_app(request) is not None)


@router.get("/{session_id}", response=SessionDetailOut, summary="Get a session + transcript tail")
@gate("session-acl")
def get_session(request: HttpRequest, session_id: uuid.UUID, full: bool = False,
                view: Literal["full", "conversation", "userinput", "opening"] | None = None):
    """A session and the tail of its transcript.

    `view` names a whole-session read instead of the tail: `full` every row,
    `conversation` user and assistant text, `userinput` what people typed, `opening`
    their first few lines, short. Omitted, the tail as before.

    `session_id` is the session's id. When no session you can read has that id,
    it is tried as the runner's `session_key` instead (a cloud session's key is
    a UUID, and it is the name the Open Sessions card shows); the response's
    `id` then differs from the one you asked for, and `session_key` is the one
    that matched. A key naming several sessions is a 409 listing their ids.
    """
    # The read rule's legs and the session's audience are asked of the same people
    # many times below (role, window, audience, menu): built once (`access.read_once`).
    with access.read_once():
        return _session_detail(request, session_id, full=full, view=view)


def _session_detail(request: HttpRequest, session_id: uuid.UUID, *, full: bool, view) -> dict:
    # Tail-first: never ship the whole transcript by default. The client gets the
    # last SESSION_TAIL_DEFAULT messages + a backward cursor; ?full=true is the
    # explicit escape hatch. Scroll-back pages via GET /{id}/messages?before=.
    try:
        session = _session_or_404(request, session_id, brain=True)
    except Http404:
        session = _session_by_key_or_404(request, session_id, brain=True)
    session._brain_only = brain_only = is_brain_only(session, request.user)
    # Opening it is seeing it: the list's `attention.unseen` reads this (`feed.unseen`).
    if not brain_only:
        seen.mark(session, request.user)
        closed_parent.opened(session, request)
    data = session_out(session, viewer=request.user)
    if data["you_are_in_it"] is False:
        asked = join_requests.latest_of(session, request.user)
        data["your_join_request"] = asked.status if asked is not None else ""
    if view is None:
        rows, has_more, oldest = transcript_read.visible_transcript(session, full=full)
    else:
        rows = transcript_read.view_messages(session, view)
        has_more, oldest = False, (rows[0].turn_index if rows else None)
    rows = _read_window(request, session, rows)
    data["messages"] = [MessageOut.from_orm(m) for m in rows]
    data["has_more_before"] = has_more
    data["oldest_loaded_turn_index"] = oldest
    # Same reader as the WS snapshot, so opening a session over REST and over
    # the socket can never disagree about whether an agent is waiting.
    # Read only through the brain's project leg: the transcript, scrubbed, and nothing else that carries
    # words (a pending question, a subagent's task, a turn's error).
    data["menu"] = None if brain_only else serializers.pending_menu(session)
    data["subagents"] = [] if brain_only else serializers.session_subagents(session)
    data["turn_status"] = None if brain_only else status_feed.status_for_session(session)
    data["delayed"] = None if brain_only else feed.move_of(feed.facts_for(session, request.user)).get("delayed")
    data["move"] = None if brain_only else transfer_requests.shown_in_chat(session, request.user)
    data["my_role"] = access.role_for(request.user, session, brain=True)
    data["can_add_people"] = access.can_add_people(request.user, session)
    data["audience"] = audience.summary(session, request.user)
    data["can_move"] = filing.can_move(request.user, session)
    data["can_delete_content"] = access.owns_words(request.user, session)
    # A sensitive conversation's key, for the reader's browser to open `sealed` with.
    data["sealed_key"] = sensitivity.sealed_key_for(
        session, user=request.user, chat_surface=sensitivity.request_is_chat_surface(request),
        keyset=sensitivity.request_is_panel_browser(request))
    return data


#: How many of a session's turns Session info lists. A long-lived chat has a
#: turn per message; the panel is for "how did this start, and what drove it
#: lately", and `turn_count` says how many there were in all.
SESSION_INFO_TURNS = 50


#: The metadata keys Session info shows, and no others: what started it and where it
#: belongs (the host's own linkage, the site, the requirements). Everything else canopy
#: keeps there is its own bookkeeping — where each turn's transcript ends
#: (`turn_end_epochs`), View receipts, Slack's history — and a new key stays unpublished
#: until someone decides it is safe.
INFO_METADATA_KEYS = frozenset({
    "source", "origin_key", "opp_slug", "opp_run_id",
    "embed_app", "via", "capability", "runner_requirements", "transcript_sourced",
    "requested_runner_id", "slack_team", "slack_channel",
})


def _info_binding(binding, *, viewer, sensitive: bool = False) -> dict | None:
    if binding is None:
        return None
    runner = binding.runner if binding.runner_id else None
    if sensitive:
        # The box's own Claude session and the task summary say what the
        # conversation is, and it says nothing outside its people.
        return {**_info_binding(binding, viewer=viewer), "transcript_id": "", "summary": ""}
    return {
        "runner_id": runner.id if runner else None,
        "runner_name": runner.name if runner else None,
        "runner_kind": runner.kind if runner else None,
        # Which login on whose machine: its owner's and the operators' (`whose_machine`).
        "host": binding.host if whose_machine.sees_whose(viewer, binding.session.workspace_id, runner) else "",
        "emdash_project": binding.emdash_project,
        "session_key": "" if binding.session.content_deleted_at else binding.session_key,
        "thread_key": binding.thread_key,
        "transcript_id": binding.transcript_id,
        "task_uid": binding.task_uid,
        "agent_task_ext_id": binding.agent_task_ext_id,
        "status": binding.status,
        "agent_status": binding.agent_status,
        "summary": binding.summary,
        "transferred_at": binding.transferred_at,
        "transferred_from_name": binding.transferred_from.name if binding.transferred_from_id else None,
        "reported_at": binding.reported_at,
        "live_seen_at": binding.live_seen_at,
        "last_interacted_at": binding.last_interacted_at,
        "updated_at": binding.updated_at,
    }


@router.get("/{session_id}/info", response=SessionInfoOut, summary="Everything stored about a session")
@gate("session-acl")
def get_session_info(request: HttpRequest, session_id: uuid.UUID):
    """What canopy stores about one session: the session itself (who opened it,
    what created it and under which parent, what it did), the runner binding
    that backs it, and the turns that drove it — each with who asked, through
    which credential and client, in which mode and on which runner. Readable by
    anyone who can read the session; turn content you may not read is blanked."""
    session = _session_or_404(request, session_id)
    binding = getattr(session, "runner_binding", None)
    turns_qs = staleness.driving_turns_of(session)
    session._turn_mode, session._turn_origin, session._turn_by_agent = feed.driving_turn(session)
    newest_claimed = (turns_qs.exclude(claimed_by=None).select_related("claimed_by")
                      .order_by("-claimed_at").first())
    session._turn_runner_name = newest_claimed.claimed_by.name if newest_claimed else None
    turns = list(
        turns_qs.select_related(
            "agent", "chat_session", "canopy_session", "claimed_by__owner", "enqueued_by", "pinned_runner",
            "requested_turn_mode_by", "raised_from_task", "initiator_user", "initiator_contact",
            "parent_turn__claimed_by",
        ).order_by("-created_at")[:SESSION_INFO_TURNS]
    )
    first = list(turns_qs.select_related("agent", "initiator_user", "initiator_contact").order_by("created_at")[:1])
    # Redacted as the rows are: whom an agent asked for is hidden with the turn's words.
    turn_access.redact([*turns, *first], request.user)
    return {
        "session": session_out(session, viewer=request.user),
        "started_by": started_by(session, first[0] if first else None),
        "metadata": {k: v for k, v in (session.metadata or {}).items() if k in INFO_METADATA_KEYS},
        "contact": str(session.contact) if session.contact_id else None,
        "updated_at": session.updated_at,
        "binding": _info_binding(binding, viewer=request.user, sensitive=sensitivity.is_sensitive(session)),
        "turns": turns,
        "turn_count": turns_qs.count(),
        "turns_limit": SESSION_INFO_TURNS,
        "participant_count": session.participants.count(),
        "message_count": session.messages.count(),
        "github_identity": _github_identity(session),
        "ownership_log": ownership.log_of(session),
        "closing": housekeeping.closing_of(session),
        "children": _children(request, session),
        "carried_approvals": _carried_approvals(session),
    }


def _children(request: HttpRequest, session) -> list[dict]:
    """This session's children the caller can read, newest first."""
    rows = (access.readable_sessions(request.user).filter(parent_session=session)
            .select_related("owner_agent", "handoff_to").distinct().order_by("-created_at")[:50])
    return [{"id": c.pk, "title": "" if sensitivity.is_sensitive(c) else c.title, "status": c.status,
             "relation": c.relation, "ownership": c.ownership,
             "handoff_to": c.handoff_to.email if c.handoff_to_id else None,
             "owner_agent_slug": c.owner_agent.slug if c.owner_agent_id else None,
             "reap_state": c.reap_state, "created_at": c.created_at} for c in rows]


def _carried_approvals(session) -> list[dict]:
    """The yes of this conversation's person that agents carried into work dispatched from it
    (`harness.dispatch_approval`), so they see every claim made with it. A sensitive
    conversation's scope stays out, like its children's titles."""
    rows = dispatch_approval.carried_from(session)
    if sensitivity.is_sensitive(session):
        rows = [{**r, "scope": ""} for r in rows]
    return rows


def _github_identity(session) -> dict:
    who = delegations.session_identity(session)
    return {"agent": who["agent"].slug if who["agent"] else "", "source": who["source"], "repo": who["repo"]}


#: Why a reader outside a sensitive conversation gets no context of a turn in it.
_NOT_THEIRS = ("this conversation holds a host's sensitive data: only the people in it can see what a turn in it may do, "
               "from canopy's chat or the site's panel")


def _is_its_own_person(request: HttpRequest, session) -> bool:
    # What a sensitive conversation's page asks (`sensitivity.NOT_IN_IT_PAGE`): one of its people, on one of its chat
    # surfaces. These views hold no words, and this is still the tightest rule that lets its people debug it.
    return (sensitivity.request_is_chat_surface(request)
            and sensitivity.is_conversation_person(session, user=request.user))


@router.get("/{session_id}/context", response=SessionContextsOut,
            summary="This session's facts, and what you could do in it now")
@gate("session-acl")  # the Session Context and your own preview follow can_read; narrowed below when sensitive
def get_session_context(request: HttpRequest, session_id: uuid.UUID):
    """`session_context`: the durable facts of this conversation, whoever is asking. `turn_context`: what would happen
    if you sent a message now, and why, from the same rule a real turn is resolved by. It predicts no admission rule,
    and reading it writes nothing. In a sensitive conversation only its own people, in canopy's chat or the site's
    panel, get `turn_context`; anyone else who can read the session gets `withheld` saying so."""
    session = _session_or_404(request, session_id)
    facts = session_context.build(session)
    theirs = not facts.sensitive or _is_its_own_person(request, session)
    out = {"session_context": context_views.session_context(facts, sees_page=theirs)}
    if not theirs:
        return {**out, "turn_context": None, "withheld": _NOT_THEIRS}
    asker = turn_context.Asker(who=request.user, verified=True,
                               chat_surface=sensitivity.request_is_chat_surface(request))
    preview = turn_context.resolve_turn_context(facts, asker, session.agent)
    return {**out, "turn_context": context_views.turn_context(preview), "withheld": ""}


@router.get("/{session_id}/turns/{turn_id}/context", response=TurnRanAsOut,
            summary="What one of this session's turns ran as, and what the rules say now")
@gate("session-acl", "turn-content")  # readable_sessions, then can_read_turn_log (no words); narrowed below when sensitive
def get_session_turn_context(request: HttpRequest, session_id: uuid.UUID, turn_id: uuid.UUID):
    """`ran_as` is what the turn ran as, recorded when it was claimed or refused. A turn older than that record has
    `status` `not_recorded`. `now` is the same asker and the same ask under today's rules, computed on this read, and
    `differs` says whether the two give a different access or profile. Readable by whoever may read the turn's log,
    and in a sensitive conversation only by its own people, in canopy's chat or the site's panel. Neither ever holds
    the prompt, a transcript, what canopy knows about the person, or a credential's value."""
    session = _session_or_404(request, session_id)
    turn = get_object_or_404(staleness.driving_turns_of(session), pk=turn_id)
    if not turn_access.can_read_turn_log(request.user, turn):
        return {"turn_id": turn.pk, "status": "withheld", "note": "you may not read this turn's log"}
    if sensitivity.any_sensitive(session, turn) and not _is_its_own_person(request, session):
        return {"turn_id": turn.pk, "status": "withheld", "note": _NOT_THEIRS}
    stored = turn.resolved_context if isinstance(turn.resolved_context, dict) else None
    now = _now_of(turn, stored)
    if stored is None:
        return {"turn_id": turn.pk, "status": "not_recorded", "now": now, "note": "not recorded"}
    if "error" in stored:
        return {"turn_id": turn.pk, "status": "unavailable", "now": now, "note": stored["error"]}
    return {"turn_id": turn.pk, "status": "recorded", "ran_as": stored, "now": now,
            "differs": (stored["access"], stored["stamped"]) != (now["access"], now["stamped"])}


def _now_of(turn, stored: dict | None) -> dict:
    # The sender's own question, as the claim asks it again (`turn_context.requested_of`).
    asked = turn_context.requested_of(turn) or (stored or {}).get("requested") or None
    now = context_views.turn_context(turn_context.for_turn(turn, turn.acting_agent, asked))
    # The turn's own mode is what it ran in. What it would be today needs a claim.
    return {**now, "review": {**now["review"], "mode": turn_context.PENDING, "basis": ""}}


@router.get("/{session_id}/slash-commands", response=list[SlashCommandOut],
            summary="The slash commands the composer offers")
@gate("session-acl")  # can_write: only someone who can send gets the list
def list_slash_commands(request: HttpRequest, session_id: uuid.UUID):
    """What `/` offers in this session's composer: the agent's launchable skills
    and what the session's runner reported it can run, leaving out internal skills
    (`user-invocable: false`), which stay in the agent's catalog. Empty for someone who can
    read the session but not send to it."""
    session = _session_or_404(request, session_id)
    if not access.can_write(request.user, session):
        return []
    return slash_commands.for_session(session)


@router.get(
    "/{session_id}/messages",
    response=MessagePageOut,
    summary="Load earlier transcript (scroll-back)",
)
@gate("session-acl")
def list_messages(
    request: HttpRequest,
    session_id: uuid.UUID,
    before: int,
    limit: int = transcript_read.SCROLLBACK_PAGE_DEFAULT,
):
    # Cursor-based backward paging: the window of `limit` messages immediately
    # older than `before` (a turn_index), chronological, + whether older exists.
    # Clamp here (not in transcript_read.messages_before, which stays a pure helper) —
    # an unclamped `?limit=-1`/`0` hits `queryset[:limit]` and raises
    # ValueError("Negative indexing is not supported"), surfacing as a 500.
    session = _session_or_404(request, session_id, brain=True)    # scrubbed and recorded (`_read_window`)
    limit = clamp_limit(limit)
    rows, has_more = transcript_read.messages_before(session, before=before, limit=limit)
    rows = _read_window(request, session, rows)
    return {
        "messages": [MessageOut.from_orm(m) for m in rows],
        "has_more_before": has_more,
    }


@router.get(
    "/{session_id}/human-inputs",
    response=HumanInputPageOut,
    summary="What people typed into a session (cursor)",
)
@gate("session-acl")  # _session_or_404 / _session_by_key_or_404, as get_session
def list_human_inputs(
    request: HttpRequest,
    session_id: uuid.UUID,
    after: int | None = None,
    limit: int = transcript_read.SCROLLBACK_PAGE_DEFAULT,
):
    """Only the human side of a session: what a person typed, oldest first,
    `limit` (≤ 500) at a time. Pass the response's `next_cursor` back as
    `after` for the next page; it is null when there is no more.

    Excluded, though some are stored on the user's side of a transcript: tool
    results, the agent's output, system rows, harness records (task
    notifications, system reminders, local command output) and the prompts
    PROGRAMS delivered — a scheduled or email turn's `/agent:turn …`, an API
    caller — and what Claude Code itself wrote as a user record: a skill's or
    slash command's injected body, the agent's own ScheduleWakeup/cron fires,
    a peer session's message, a compaction summary, a subagent's records. Those
    are decided by the transcript record's own flags (`content.record`, captured
    by the runner); a row shipped before runners captured them falls back to the
    session's own rows (the tool call that carried the prompt, the Skill result
    it follows) and, last, to text shape (`transcript_read.InjectedPrompts`).

    A session with no durable transcript yet (a local runner session before its
    backfill) answers from the runner's recent tail, `source: "tail"`, unpaged.
    Same access rule as `GET /{id}`, and `session_id` may likewise be the
    runner's `session_key`.
    """
    try:
        session = _session_or_404(request, session_id, brain=True)    # scrubbed and recorded below
    except Http404:
        session = _session_by_key_or_404(request, session_id, brain=True)
    rows, next_cursor, source = transcript_read.human_inputs(
        session, after=after, limit=clamp_limit(limit))
    rows = transcript_read.brain_redacted(session, rows, user=request.user)
    return {
        "messages": [MessageOut.from_orm(m) for m in rows],
        "next_cursor": next_cursor,
        "source": source,
    }


@router.post("/{session_id}/attach", response=StreamStateOut, summary="Attach a viewer (start live streaming)")
@gate("session-acl", kind="conversation")  # READ gate on a POST (viewer signal)
def attach_session(request: HttpRequest, session_id: uuid.UUID):
    """Count this viewer in, and ask the session's runner to stream it live.
    Only someone who may pull from that box (`access.may_pull`: its owner, or
    someone let in to write) starts streaming; anyone else who can read it is
    answered with the current state and asks nothing of the machine."""
    session = _session_or_404(request, session_id)
    if not access.may_pull(request.user, session):
        return {"streaming": transcript_ingest.stream_desired(session)}
    return {"streaming": transcript_ingest.attach_session(session)}


@router.post("/{session_id}/detach", response=StreamStateOut, summary="Detach a viewer (stop when last leaves)")
@gate("session-acl", kind="conversation")  # READ gate on a POST
def detach_session(request: HttpRequest, session_id: uuid.UUID):
    """The other half of `attach`: a no-op for a reader whose attach was one."""
    session = _session_or_404(request, session_id)
    if not access.may_pull(request.user, session):
        return {"streaming": transcript_ingest.stream_desired(session)}
    return {"streaming": transcript_ingest.detach_session(session)}


@router.post("/{session_id}/backfill", response=BackfillStateOut, summary="Request full history from the runner")
@gate("session-acl", kind="conversation")  # READ gate on a POST
def request_backfill(request: HttpRequest, session_id: uuid.UUID):
    """Ask the session's runner to ship its full history. Only someone who may
    pull from that box (`access.may_pull`); anyone else reads what is stored (403)."""
    session = _session_or_404(request, session_id)
    if not access.may_pull(request.user, session):
        raise ProblemError(403, "History is asked of a machine only by its owner",
                           detail=access.PULL_REFUSED)
    # A sensitive-data runner's session is refused (409): that box keeps its
    # transcripts to itself (`transcript_read.backfill_refused`).
    try:
        return {"status": transcript_read.request_backfill(session)}
    except transcript_read.BackfillRefusedError as exc:
        raise ProblemError(409, "History is not asked of a sensitive-data runner",
                           detail=str(exc)) from exc


@router.get("/{session_id}/export", response=SessionExportOut,
            summary="Export a session's conversation to pick it up in your own Claude")
@gate("session-acl", "self")  # visible AND you started it
def export_session(request: HttpRequest, session_id: uuid.UUID):
    """This session as readable markdown — the same rows the web view shows, tool
    output shortened — for handing to your own Claude so it can see where the
    work stands and carry on. For when the runner
    is out of tokens, or you want to take it from here yourself.

    `canopy runner export <session>` saves it to a file and prints the prompt to
    start from. Only the person who started the session can export it."""
    # Creator only, deliberately narrower than the session ACL: editors and
    # participants can drive a session, but taking its conversation off canopy is
    # the starter's call. An embedding site
    # acting for that user is refused — a widget is not a way to lift a chat out.
    # Built server-side from Message rows (`exports.build_markdown`); the runner's
    # raw transcript is never asked for.
    if delegation.acting_app(request) is not None:
        raise HttpError(403, "session export is not available to an embedded site")
    session = _session_or_404(request, session_id)
    if session.created_by_id is None or session.created_by_id != request.user.pk:
        raise HttpError(403, "only the person who started this session can export it")
    if sensitivity.is_sensitive(session):
        raise HttpError(403, sensitivity.REFUSAL)
    markdown, count = exports.build_markdown(session)
    if not count:
        raise HttpError(409, "this session has no conversation to export yet")
    return {"session_id": session.id, "title": session.title or "",
            "message_count": count, "markdown": markdown}
