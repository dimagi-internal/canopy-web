"""Starting, steering and ending a session: create, send, fork, archive, close."""
from __future__ import annotations

import copy
import re
import uuid

from django.http import HttpRequest
from django.utils import timezone
from ninja.errors import HttpError

from apps.agents import app_entries
from apps.agents import services as agent_services
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.embedding import delegation
from apps.harness import acting_person, clis, rider_standing, sensitivity, turn_asker
from apps.harness import initiator as who
from apps.harness.models import Runner, Turn
from apps.realtime import groups
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import (
    access,
    child_signals,
    close_policy,
    content_deletion,
    continue_as_yourself,
    control,
    conversation_keys,
    filing,
    maintenance,
    out_of_reach,
    ownership,
    placement,
    send_paths,
    services,
    still_in_use,
)
from . import send as cs_send

# The one session router and the helpers its routes share; api.py imports this
# module after defining them.
from .api import (
    _in_it_or_403,
    _session_or_404,
    _site_scoped,
    _visible_slugs,
    router,
)
from .models import Session
from .schemas import (
    ContinueIn,
    ForkIn,
    MenuAnswerIn,
    MessageOut,
    NoisePurgeIn,
    NoisePurgeOut,
    NoiseReportOut,
    PlaceIn,
    ResetIn,
    ResetOut,
    ResetSummaryOut,
    SendIn,
    SendOut,
    SessionContentDeletedOut,
    SessionCreateIn,
    SessionMoveIn,
    SessionNotifyIn,
    SessionOut,
    SessionTitleIn,
    TurnOutMinimal,
)
from .session_row import session_out

#: Published operationIds keep this app's label (apps/api/api.py `_app_label`): an
#: operationId is an MCP tool name and a `generated.ts` key.
OPERATION_LABEL = "canopy_sessions"


def _set_status(request: HttpRequest, session_id: uuid.UUID, status: str, *, even_if_in_use: bool = False) -> dict:
    session = _session_or_404(request, session_id, write=True)   # membership gate: non-member -> 404
    if status == Session.ARCHIVED:
        if not even_if_in_use and (why := still_in_use.refusal(request.user, session, verb="archive")):
            raise HttpError(409, why)
        was_open = session.status != Session.ARCHIVED
        control.archive_session(session, by=control.person_name(request.user), user=request.user)
        (ownership.note_closed if was_open else ownership.note_closed_again)(session, request.user)
    else:
        control.unarchive_session(session, user=request.user)
    return session_out(session, viewer=request.user)


@router.post("/", response={200: SessionOut, **refusals(422)}, summary="Create a chat session")
# wsvc.current_workspace; any member may start a chat
@gate(
    "member",
    kind="conversation",
    viewer_write=(
        "starting a chat with an agent is the interaction tier a viewer holds"
    ),
)
def create_session(request: HttpRequest, payload: SessionCreateIn):
    """Create a chat session. Started from inside a canopy session? Pass
    `parent={turn, session}` (the caller-context hook prints both ids) so the new
    session records where it came from and includes that conversation's people.
    An agent's login creating such a child says who owns it — `ownership: managed`
    (AI-managed: an agent drives it to done and it reports back to its parent with
    `report_back_to_parent`; it may outlive the turn that started it) or `handoff`
    (a named person takes it over) with a one-line `handoff_reason`
    (and `handoff_to`, default the person its turn works for) — or is refused 422
    `ownership_required`; more open managed children than its turn may hold, or a
    chain too deep, is 422 `spawn_cap`.
    An agent and a project together, a CLI the target cannot run (a chat with no
    agent runs on Claude Code only), or no workspace to start it in, is a 422."""
    if payload.agent_slug and payload.project:
        raise HttpError(422, "a session targets an agent or a project, not both")
    guest_app = _guest_app(request)
    try:
        workspace = (guest_app[0] if guest_app else
                     wsvc.current_workspace(request.user, getattr(request, "workspace_slug", None)))
    except ValueError as exc:
        raise HttpError(422, str(exc))
    agent = None
    if payload.agent_slug:
        agent = agent_services.get_agent(payload.agent_slug)
        if agent is None or agent.workspace_id != workspace.slug:
            raise HttpError(404, f"agent '{payload.agent_slug}' not found in this workspace")
    if guest_app and (agent is None or not app_entries.entry_for_app(agent.interface, guest_app[1])):
        # A guest starts a chat only with an agent bound to the app they are in, never anything else here.
        raise HttpError(404, f"agent '{payload.agent_slug}' not found in this workspace")
    # A site acting for its visitor may open a chat only with an agent it
    # offers — and never an agent-less (project) session, which no site offers.
    offered = delegation.offered_for(request)
    if offered is not None and (agent is None or agent.pk not in offered):
        raise HttpError(404, f"agent '{payload.agent_slug}' not found in this workspace")
    try:
        metadata = services.host_metadata(payload.metadata)
    except ValueError as exc:
        raise HttpError(422, str(exc))
    # `embed_app` and the site's runner requirements are SERVER-OWNED, from the
    # delegated token (a client-supplied value was discarded by host_metadata on
    # every auth path). `origin_key` is deliberately NOT touched: it is a finer,
    # host-chosen scope (ace-web derives one per ace workspace from a
    # membership-checked path). See tests/test_embed_session_provenance.py.
    services.stamp_host_metadata(metadata, request)
    # A sensitive site's conversation is sealed to its people's vault keys: someone
    # without one is refused HERE, before an empty conversation exists, in the
    # sentence the panel shows them (`conversation_keys.CannotHold`).
    if sensitivity.is_sensitive(Session(metadata=metadata)):
        _holder_or_422(user=request.user)
        if payload.cli and payload.cli not in clis.SENSITIVE_CLIS:
            raise HttpError(422, "a conversation holding this site's sensitive data runs on "
                                 "Claude Code only")
    if (refused := clis.refusal(agent, payload.cli or "")) is not None:
        raise HttpError(422, refused)
    # A key pair made in the starter's browser: if this conversation is (or becomes)
    # sensitive its words are sealed to it, and canopy-web never sees its private half.
    offered = None
    if payload.conversation_key is not None:
        try:
            offered = conversation_keys.check_offer(request.user, payload.conversation_key.model_dump(mode="json"))
        except conversation_keys.WrapRefused as exc:
            raise HttpError(422, str(exc)) from None
    if payload.fleet_id and not payload.runner_id:
        # "On the fleet": the fleet picks the machine now, by its own rules, among
        # those this person may choose; the first send re-picks if it has left
        # service by then (`placement._resolve_placement`).
        draft = Session(agent=agent, project=payload.project, workspace=workspace,
                        metadata=metadata, cli=payload.cli or "")
        member = placement.fleet_member_for(draft, payload.fleet_id, user=request.user)
        if member is None:
            raise HttpError(422, "no machine of that runner fleet can take this chat right now; "
                                 "start it on Auto, or try again in a minute")
        metadata["requested_runner_id"] = str(member.pk)
        metadata["requested_fleet_id"] = str(payload.fleet_id)
    elif payload.runner_id:
        # The stash is consumed on the first send WITHOUT asking who may choose
        # (placement._resolve_placement), so the choice is decided here, by the one
        # placement rule every route asks (`placement.may_place`): for a chat with
        # an agent its admins may pin any box, anyone else only a box they
        # administer; for a project chat, only someone who administers the box.
        # An id that names no runner is left as before — the first send ignores
        # it — and the message names no runner: the id may be one the caller
        # cannot see.
        requested = Runner.objects.filter(pk=payload.runner_id).first()
        draft = Session(agent=agent, project=payload.project)
        if requested is not None and not placement.may_place(request.user, draft, requested):
            if agent is not None:
                raise HttpError(
                    403,
                    f"running {agent.slug} on a chosen runner is for the agent's owner or "
                    "admins, or for someone who administers that runner; start the chat "
                    "without a runner and the agent's routing places it",
                )
            raise HttpError(403, placement.PROJECT_CHAT_PLACEMENT_REFUSED.format(
                runner="a chosen runner"))
        # Directed new chat: stashed for the session's first send to pin onto
        # (as long as it's still unbound at that point) — see send.send_message.
        metadata["requested_runner_id"] = str(payload.runner_id)
    # Who owns it, decided before anything is written: an agent's child declares a mode
    # (`ownership.for_create`, 422 `ownership_required` / `spawn_cap`).
    declared = ownership.for_create(request.user, parent=payload.parent,
                                    asked=ownership.requested(payload), workspace_slug=workspace.slug)
    session = services.create_session(
        workspace=workspace, created_by=request.user, agent=agent,
        project=payload.project, title=payload.title, metadata=metadata,
        parent=payload.parent, conversation_key=offered, cli=payload.cli or "",
        ownership=declared, closing=close_policy.Setting(payload.close_when_finished),
    )
    _ring_prepare(session)
    return session_out(session, viewer=request.user)


def _guest_app(request: HttpRequest):
    """`(workspace, app key)` when a GUEST starts a chat from canopy's own panel on a page of an app their scope
    names (the token's `page_app`, checked when it was minted and again here), else None. The one way a guest
    starts a conversation: in that app's workspace, held in that app (`stamp_host_metadata`)."""
    page_app = getattr(request, "page_app", "") if getattr(request, "own_panel", False) else ""
    if not page_app:
        return None
    slug, key = app_entries.split(page_app)
    if wsvc.is_member(request.user, slug) or not app_entries.may_open(request.user, slug, key):
        return None
    ws = Workspace.objects.filter(slug=slug).first()
    return (ws, key) if ws is not None else None


def _holder_or_422(*, user=None, contact=None) -> None:
    try:
        conversation_keys.check_holder(user=user, contact=contact)
    except conversation_keys.CannotHold as exc:
        raise HttpError(422, str(exc)) from None


# A one-segment path: registered before `/{session_id}` (api_read), which would
# otherwise take "reset" as a session id and 405 on its GET-only view — see the
# import order at the bottom of api.py.
@router.post("/reset", response=ResetSummaryOut, summary="Reset every visible session")
@gate("session-acl", kind="conversation")  # readable rows filtered to can_write
def reset_sessions(request: HttpRequest, payload: ResetIn):
    """Bulk reset, scoped to the workspaces the caller can see (and to the pinned
    one on a tenant route). Use `dry_run` to see what would happen first.

    `prune_ghosts` additionally DELETES runner-discovered sessions that have no
    binding at all: they can neither be shown nor rebuilt, and the next session
    report re-creates any whose task is still open. Chats a human started are
    never pruned.
    """
    # Only sessions you may act in: scoping by workspace alone would let a co-tenant
    # reset — and with `prune_ghosts`, delete — conversations they cannot read.
    readable = _site_scoped(
        request, access.readable_sessions(request.user, workspace_slugs=_visible_slugs(request, bulk_write=True)))
    rows = [
        s for s in readable.select_related("created_by", "runner_binding", "runner_binding__runner",
                                                "runner_binding__runner__owner")
        .order_by("created_at")
        if access.can_write(request.user, s)
    ]
    return services.reset_sessions(
        rows, prune_ghosts=payload.prune_ghosts, dry_run=payload.dry_run
    )


@router.get("/noise", response=NoiseReportOut, summary="Find harness output stored as your messages")
@gate("session-acl")  # rows of sessions the caller can read
def audit_session_noise(request: HttpRequest, session_id: uuid.UUID | None = None, sample: int = 5):
    """Report harness output stored as USER messages in your sessions.

    Claude Code writes task notifications, system reminders, skill bodies and
    interrupt markers as `type: "user"` transcript records, so they can land in
    the store looking like something a person typed. Ingest filters them now;
    this finds rows written before a given prefix was recognised.

    `session_id` restricts it to one session; omitted, it sweeps every session
    you can read — and then a caller whose workspaces sit in more than one
    tenant tree must name the workspace. `sample` (clamped to 50) is how many
    example rows to include. Read-only: `purge_session_noise` deletes.
    """
    slugs = _visible_slugs(request) if session_id else _visible_slugs(request, listing=True)
    return maintenance.audit_noise(workspace_slugs=slugs, session_id=session_id,
                                   sample=sample, user=request.user)


@router.post("/noise/purge", response=NoisePurgeOut,
             summary="Delete harness output stored as your messages")
@gate("session-acl", kind="conversation")  # write; readable sessions, write scope when applied
def purge_session_noise(request: HttpRequest, payload: NoisePurgeIn):
    """Delete the rows `audit_session_noise` reports.

    DRY RUN BY DEFAULT: without `apply: true` this reports what WOULD go and
    deletes nothing. Deleting is irreversible and the match is only as good as
    the current prefix list, so the intended sequence is audit, read the count,
    then apply. Only sessions you can read; a sweep that deletes covers exactly
    the workspace named (never the ones below it).
    """
    if payload.session_id:
        slugs = _visible_slugs(request)
    else:
        slugs = _visible_slugs(request, bulk_write=True) if payload.apply \
            else _visible_slugs(request, listing=True)
    return maintenance.purge_noise(workspace_slugs=slugs, session_id=payload.session_id,
                                   sample=payload.sample, apply=payload.apply, user=request.user)


@router.post("/{session_id}/archive", response=SessionOut, summary="Archive a session")
@gate("session-acl", kind="conversation")  # write
def archive_session(request: HttpRequest, session_id: uuid.UUID, even_if_in_use: bool = False):
    """Retire a session by hand. The escape hatch for a web chat — no runner will ever
    report it archived — and for retiring a row without touching emdash (that is
    `/close`). Its queued and running turns are cancelled, and its runner's next
    report does not revive it while the task stays open. Idempotent, and never
    destructive: /unarchive brings it straight back, and so does sending to it.

    409 for an AGENT when the session is working now or a person wrote in it in the last
    hours, unless it is a child that agent manages or the session it is speaking from:
    pass `even_if_in_use` when its person asked for this very session to end."""
    return _set_status(request, session_id, Session.ARCHIVED, even_if_in_use=even_if_in_use)


@router.post("/{session_id}/reset", response=ResetOut, summary="Reset a session from its transcript")
@gate("session-acl", kind="conversation")  # write
def reset_session(request: HttpRequest, session_id: uuid.UUID, dry_run: bool = False):
    """Drop this session's derived messages and re-derive them from the runner's
    transcript.

    A first-class action, not a repair: once the transcript is the durable record,
    these rows are a CACHE of a file on the runner's disk, so rebuilding them is
    cheap and repeatable — the thing you reach for constantly while building, and
    the way to pick up history the old per-turn projection could never capture.

    Refuses (200 with ok=false + a reason) rather than erroring when there is
    nothing to re-derive from: `no_binding` (no pointer to a transcript) or
    `runner_unreachable` (its box is offline — try again when it's back). Turns
    and their event ledger are never touched; nothing can rebuild those.
    """
    session = _session_or_404(request, session_id, write=True)   # membership gate: non-member -> 404
    return services.reset_session(session, dry_run=dry_run)


@router.post("/{session_id}/unarchive", response=SessionOut, summary="Unarchive a session")
@gate("session-acl", kind="conversation")  # write
def unarchive_session(request: HttpRequest, session_id: uuid.UUID):
    """Undo an archive. Note this clears only the WRITTEN half: a runner session that
    is also past SESSION_STALE_AFTER stays out of `state=active` until its runner
    reports it again, because that half is derived on every read."""
    return _set_status(request, session_id, Session.ACTIVE)


@router.put("/{session_id}/notify", response=SessionOut, summary="Set a session's completion notifications")
@gate("session-acl", kind="conversation")  # write
def set_session_notify(request: HttpRequest, session_id: uuid.UUID, payload: SessionNotifyIn):
    """`every_completion: true` pushes a notification each time a turn in this
    session finishes. Off (the default), one notification is sent once the session
    has been quiet for your chosen number of minutes."""
    session = _session_or_404(request, session_id, write=True)
    if session.notify_every_completion != payload.every_completion:
        session.notify_every_completion = payload.every_completion
        session.save(update_fields=["notify_every_completion", "updated_at"])
    return session_out(session, viewer=request.user)


@router.put("/{session_id}/title", response=SessionOut, summary="Rename a session")
@gate("session-acl", kind="conversation")  # write
def set_session_title(request: HttpRequest, session_id: uuid.UUID, payload: SessionTitleIn):
    """Give this session a title of your own. A title somebody typed is never
    replaced by the emdash task name or the first message; a blank one clears
    it, and the session is named again the way an untitled one is. Renames the
    session in canopy only — the emdash task keeps its name."""
    session = _session_or_404(request, session_id, write=True)
    title = " ".join(payload.title.split())[:200]
    # A sensitive conversation keeps no title: a name is shown in every list,
    # Home and push, where its words never go. Clearing one is still allowed.
    if title and sensitivity.is_sensitive(session):
        raise HttpError(422, sensitivity.NO_TITLE)
    if session.title != title:
        session.title = title
        session.save(update_fields=["title", "updated_at"])
        groups.publish(
            groups.session_group(session.pk),
            {"type": "session.title_updated", "title": title},
        )
    return session_out(session, viewer=request.user)


@router.post("/{session_id}/move", response=SessionOut, summary="Move a session to another workspace")
# filing.move: read gate, then the session's own person (creator / runner owner),
# then content.write in the TARGET workspace; an agent's session is a 422.
@gate("session-acl", "content.write", kind="conversation")
def move_session(request: HttpRequest, session_id: uuid.UUID, payload: SessionMoveIn):
    """File this session in another workspace you belong to.

    Only the person whose session it is may move it: its creator for a web chat,
    or the owner of the runner it was discovered on for an emdash session. The
    target must be a workspace you are an editor (or better) in. An agent's
    session cannot be moved (422) — it belongs to the agent's workspace.

    Tenant-first: afterwards only members of the target can see it. Participants
    who are not members of the target are removed from the chat. Your runner
    re-reporting the session never moves it back. Moving to the workspace it is
    already in is a no-op."""
    session = _session_or_404(request, session_id)
    try:
        filing.move(session, payload.workspace, by=request.user)
    except filing.FilingError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    return session_out(session, viewer=request.user)


@router.post("/{session_id}/send", response={200: SendOut, **refusals(409)}, summary="Send a message")
@gate("session-acl", kind="conversation")  # write
def send(request: HttpRequest, session_id: uuid.UUID, payload: SendIn):
    """Send a message into a session; the reply streams to it.

    An agent's message that is no use once the session's running turn is over (a warning about what it is about to do):
    send it with `before_turn_ends`.

    409 `caller_conversation`: this session is confined to what one caller may ask of the
    agent, and your message would run as the whole agent. Nothing is sent. Continue it as
    yourself instead: `POST /api/canopy-sessions/{session_id}/continue`."""
    session = _session_or_404(request, session_id, write=True)
    if not payload.text.strip():
        raise HttpError(422, "message text is required")
    # The page this was sent from: the agent reaches its site through that page's grant.
    services.note_request_grant(session, request)
    side = child_signals.side_send_note(child_signals.caller_session(), session)
    message, turn = send_paths.send_from(
        "rest", session=session, text=payload.text, user=request.user,
        client_id=payload.client_id,
        runner_requirements=getattr(request, "runner_requirements", ()),
        chat_surface=sensitivity.request_is_chat_surface(request),
        initiator=who.for_request(request, via=who.channel(request, "chat")),
        placement=payload.placement, origin=payload.origin, parent=payload.parent,
        origin_ref={**({"clear_prompt": True} if payload.clear_prompt else {}),
                    **({rider_standing.BEFORE_TURN_ENDS: True} if payload.before_turn_ends else {})} or None,
    )
    # The socket path commits the sender's server draft; this one clears it here,
    # or a line sent here would stay in the draft and come back on every later
    # connect as "<you> is typing". Tells the room with the same frame the socket
    # sends (`draft.updated`, rendered per recipient by the consumer).
    cs_send.clear_draft_after_http_send(session, request.user, payload.text)
    behind, wait = _waits_behind(turn)
    return {"turn_id": turn.id if turn else None, "message": MessageOut.from_orm(message),
            "queued_behind": behind, "note": " ".join(n for n in (send_paths.not_run_note(turn), _missing_files(turn), wait,
                                                                      side) if n)}


#: What a composer types into a message where a file was placed; N is the Nth file sent with it.
_FILE_PLACEHOLDER = re.compile(r"\[(?:Image|File) #(\d+)\]")


def _missing_files(turn) -> str:
    """The sender's note when `turn`'s message names a file that did not come with it, or ""."""
    if turn is None:
        return ""
    came = len((turn.origin_ref or {}).get("attachments") or [])
    names = list(dict.fromkeys(m.group(0) for m in _FILE_PLACEHOLDER.finditer(turn.prompt or "")
                               if not 1 <= int(m.group(1)) <= came))
    if not names:
        return ""
    return (f"The message names {', '.join(names[:5])}, but no file came with this message for "
            f"{'it' if len(names) == 1 else 'them'}, so the agent cannot see {'it' if len(names) == 1 else 'them'}. "
            "Attach the file to the session and send again.")


def _waits_behind(turn) -> tuple[dict | None, str]:
    """(the running turn a just-queued `turn` waits behind, the sender's note), or (None, "").
    A runner that delivers into a running turn never makes one wait (`routing_orders.blocking_turn`)."""
    if turn is None:
        return None, ""
    # As it is now: a runner can claim it between the send and this note, and a
    # claimed turn waits behind nothing (least of all itself).
    turn.refresh_from_db(fields=["status"])
    if turn.status != Turn.QUEUED:
        return None, ""
    from apps.harness import routing_orders  # noqa: PLC0415 — as the claim's own rule

    held = routing_orders.blocking_turn(turn)
    if held is None or held.pk == turn.pk:
        return None, ""
    since = held.claimed_at or held.created_at
    mins = max(0, int((timezone.now() - since).total_seconds() // 60))
    return ({"turn_id": held.pk, "since": since},
            f"Queued: a turn has been running in that session for {mins} min and the agent reads this "
            f"message only when it ends. Not delivered yet: turn_id {turn.pk} is `queued` until it is "
            "(get_turn), and cancel_turn takes the message back while it is. If the agent must see it now, "
            + ("take it back (cancel_turn) and send it again with before_turn_ends."
               if _the_mark_would_deliver(turn, held) else
               "stop the running turn (stop_session_turn, which drops this queued message too) and send it again."))


def _the_mark_would_deliver(turn, held) -> bool:
    """Whether `turn`, which waits behind `held`, would be delivered into it had its sender marked it."""
    from apps.harness import routing_orders  # noqa: PLC0415 — as the claim's own rule

    asked = copy.copy(turn)
    asked.origin_ref = {**(turn.origin_ref or {}), rider_standing.BEFORE_TURN_ENDS: True}
    return rider_standing.marked(asked) and routing_orders.may_ride(asked, held)


@router.post(
    "/{session_id}/place", response=TurnOutMinimal,
    summary="Re-pin a session's oldest queued turn to a runner",
)
@gate("session-acl", kind="conversation")  # write
def place(request: HttpRequest, session_id: uuid.UUID, payload: PlaceIn):
    # The chat banner's after-the-fact directed-placement decision (vs. `runner_id`
    # on create / `placement` on send, which only apply to a turn at enqueue time).
    session = _session_or_404(request, session_id, write=True)
    try:
        turn = placement.place_queued_turn(session=session, placement=payload.placement,
                                          user=request.user)
    except LookupError as exc:
        raise HttpError(404, str(exc))
    except ValueError as exc:
        raise HttpError(422, str(exc))
    return turn


@router.post("/{session_id}/continue", response={200: SessionOut, **refusals(403, 409)},
             summary="Continue a caller's conversation as yourself")
# Reading the source is enough: nothing is written in it. What the new session may do is the
# rule's answer for this person, and it must be the whole agent (`continue_as_yourself.start`).
@gate("session-acl", kind="conversation")
def continue_session(request: HttpRequest, session_id: uuid.UUID, payload: ContinueIn):
    """Start your own session with the same agent from a conversation that is confined to
    what its caller may ask. Its first message is `text`, with the earlier conversation
    quoted for reference. Only you are in the new session; it records the conversation it
    came from, which is left as it is.

    For a person who can read the conversation and may use the whole agent (403 otherwise).
    403 for a conversation holding a host's sensitive data. 409 for a review chat, one whose
    content was deleted, or one that is not confined to a caller (write in it, or fork it)."""
    source = _session_or_404(request, session_id)
    session = continue_as_yourself.start(
        source, request.user, text=payload.text,
        initiator=who.for_request(request, via=who.channel(request, "chat")),
        chat_surface=sensitivity.request_is_chat_surface(request),
        runner_requirements=getattr(request, "runner_requirements", ()))
    return session_out(session, viewer=request.user)


@router.post("/{session_id}/fork", response=SessionOut, summary="Fork a session from a message")
@gate("session-acl", kind="conversation")  # write
def fork_session(request: HttpRequest, session_id: uuid.UUID, payload: ForkIn):
    """Start a new session from this one's conversation up to the end of the turn
    `turn_index` belongs to. The new session runs on the same runner, in the same
    worktree, so both see the same files. Its own transcript is cut on the runner
    when its first message is sent; until then it holds a copy of the history.

    Needs a runner on the Claude CLI runtime (422 otherwise). 404 for an unknown
    message; 409 when the cut would fall inside a turn that is still running. An agent
    says who owns the fork (`ownership`, else 422 `ownership_required`)."""
    session = _session_or_404(request, session_id, write=True)
    _in_it_or_403(request, session)
    # A fork of a sensitive conversation carries its key, its people's wraps and its
    # agent's memory into a conversation its forker owns: the owner's act, as adding
    # someone is (`access.can_share`), never an editor's.
    if sensitivity.is_sensitive(session) and not access.can_share(request.user, session):
        raise HttpError(403, sensitivity.NOT_OWNER_FORK)
    declared = ownership.for_create(request.user, parent={"session": str(session.pk)},
                                    asked=ownership.requested(payload), workspace_slug=session.workspace_id)
    try:
        fork = placement.fork_session(session=session, turn_index=payload.turn_index,
                                     user=request.user, ownership=declared)
    except LookupError as exc:
        raise HttpError(404, str(exc))
    except RuntimeError as exc:
        raise HttpError(409, str(exc))
    except ValueError as exc:
        raise HttpError(422, str(exc))
    return session_out(fork, viewer=request.user)


@router.post(
    "/{session_id}/answer-menu", response=dict,
    summary="Answer the dialog an agent is blocked on",
)
@gate("session-acl", kind="conversation")  # write
def answer_menu(request: HttpRequest, session_id: uuid.UUID, payload: MenuAnswerIn):
    """Answer the dialog an agent is blocked on: an `AskUserQuestion` (`option`, or
    `selections` for several questions) or a permission prompt. `option: null` refuses.
    The agent managing a child session may answer the child's question this way; a
    person's answer in a managed child is told to the conversation managing it.

    A refusal is a 200 with `ok:false` and a stable reason, not a 4xx: the dialog
    can go stale between the phone rendering it and a thumb reaching it, and the
    runner can go offline in between — both ordinary, neither a client error.
    Same shape `reset` uses for the same reason.
    """
    session = _session_or_404(request, session_id, write=True)
    binding = getattr(session, "runner_binding", None)
    menu = (binding.pending_question if binding is not None else None) or None
    outcome = control.answer_menu(session=session, option=payload.option,
                                   selections=payload.selections,
                                   texts=payload.texts)
    if outcome == "sent" and session.ownership == ownership.MANAGED:
        # A person deciding in a managed child: the conversation managing it hears what they chose.
        child_signals.tell_answered(session, request.user, menu=menu, option=payload.option,
                                    selections=payload.selections, texts=payload.texts,
                                    answer_id=str((binding.pending_answer or {}).get("id") or ""))
    return {"ok": outcome == "sent", "reason": "" if outcome == "sent" else outcome}


@router.post("/{session_id}/close", response=dict, summary="Close a session for good")
@gate("session-acl", kind="conversation")  # write
def close_session(request: HttpRequest, session_id: uuid.UUID, even_if_in_use: bool = False,
                  take_reports: bool = False):
    """End a session — delete its emdash task if a runner is reporting one, or
    archive it outright if nothing exists on a box.

    `closing: true` means the close was relayed to a runner and the row is still
    listed: the runner deletes the task and its next report retires the session.
    `closing: false` with `ok: true` means it is already done. A refusal is a 200
    with `ok:false` and a stable reason (`unavailable`, `already_closed`, `in_use`, `out_of_reach`), never a
    4xx — same shape `answer-menu` and `reset` use, for the same reason.

    `in_use` is for an AGENT only: the session is working now, or a person wrote in it in
    the last hours, and it is neither a child that agent manages nor the session it is
    speaking from. `detail` says which. Pass `even_if_in_use` when its person asked for
    this very session to end.

    Pass `take_reports` when you close a child your own conversation manages: `reports` is then what it
    had reported and you had not been given yet. Read them here: they no longer arrive as messages, each of
    which would start you again.

    `out_of_reach` is for an AGENT too: it manages this session from outside its workspace, so canopy closes it,
    not the agent. `detail` says so.

    There is deliberately no `unbound` refusal: a session with no binding has
    nothing on a box, which is the second branch rather than an error.
    """
    if far := out_of_reach.refusal(request.user, session_id):
        if far["reason"] == "already_closed":
            ownership.note_closed_again(Session.objects.get(pk=session_id), request.user)
        return far
    session = _session_or_404(request, session_id, write=True)   # membership gate: non-member -> 404
    if not even_if_in_use and (why := still_in_use.refusal(request.user, session, verb="close")):
        return {"ok": False, "closing": False, "reason": still_in_use.IN_USE, "detail": why}
    outcome = control.close_session(session=session)
    ok = outcome in ("closing", "closed")
    if ok:
        ownership.note_closed(session, request.user)
    elif outcome == "already_closed":
        ownership.note_closed_again(session, request.user)
    reports = (child_signals.take_reports(session, _speaking_from(request))
               if take_reports and (ok or outcome == "already_closed") else [])
    return {"ok": ok, "closing": outcome == "closing", "reason": "" if ok else outcome,
            **({"reports": reports} if reports else {})}


def _speaking_from(request: HttpRequest) -> Session | None:
    """The conversation of the agent's own running turn this request is made in, or None."""
    served = turn_asker.serving(request.user, getattr(request, "auth_credential", None))
    if served is None:
        return None
    turn, session_id = served
    return Session.objects.filter(pk=session_id).first() if session_id else sensitivity.conversation_of(turn)


@router.delete("/{session_id}/content", response=SessionContentDeletedOut,
               summary="Permanently delete your session's stored words")
# Only the person, as themselves: `acting_person` refuses an agent's login, any turn's
# token and a runner; `delegated` (a site's token for its visitor) is refused beside it.
# `owns_words` gives no role an override, workspace owners and agent admins included.
@gate("session-acl", kind="conversation")
def delete_session_content(request: HttpRequest, session_id: uuid.UUID):
    """Delete everything canopy stores of what was said in your own session: its messages
    (sealed ones and their key included), transcript rows, attachments, drafts, its turns'
    prompts, notes and logs, and its title. It cannot be undone. The session's row and ids
    stay, so analytics does not change, and it is archived.

    Your runner will not upload it again: the session stops being asked of your computer and
    anything it still ships is dropped, whether or not a coach reviews you.

    This does not reach: the copy on your computer; a coach's existing notes, logs and mailbox;
    any chat a review request opened; Slack's own copy and share links; memory facts; artifacts
    made from the session; and work it dispatched to other agents.

    Only the person whose session it is may do this, signed in as themselves: 403 for anyone
    else, and for an agent's login or a token issued to a turn; no admin can override it. 409
    while a turn is running, while it is being moved, when someone else is or was in the
    conversation, or while a fork holds a copy. Deleting again does nothing. 503 when a file's
    stored copy could not be removed: files already removed stay removed, everything else is
    still there, and trying again finishes the rest."""
    session = _session_or_404(request, session_id)
    if acting_person.refusal(request) is not None or delegation.acting_app(request) is not None:
        raise HttpError(403, "Only the person whose session this is can delete it, signed in as "
                             "themselves. An agent or a token given to a turn cannot.")
    if not access.owns_words(request.user, session):
        raise HttpError(403, "Only the person whose session this is can delete it. Nobody else "
                             "can, admins included.")
    if access.is_content_deleted(session):
        return {"deleted_at": session.content_deleted_at, "messages": 0, "attachments": 0, "turns": 0}
    if access.others_in_it(request.user, session):
        raise HttpError(409, "Other people are or were in this conversation, so it is theirs too. "
                             "It can only be deleted while it is yours alone.")
    if (why := content_deletion.blocker(session)) is not None:
        raise HttpError(409, content_deletion.REFUSALS[why])
    try:
        counts = content_deletion.delete_content(session, by=request.user)
    except content_deletion.BytesRemain:
        raise HttpError(503, "A file attached to this session could not be removed, so the delete "
                             "stopped. Files already removed stay removed, and the rest of the "
                             "session is still here. Try again to finish.") from None
    except ValueError as exc:  # it started working in between
        raise HttpError(409, content_deletion.REFUSALS.get(str(exc), str(exc))) from None
    session.refresh_from_db(fields=["content_deleted_at"])
    return {"deleted_at": session.content_deleted_at, **counts}


@router.post("/{session_id}/stop", response=dict,
             summary="Stop this session: cancel its open turns, or interrupt its agent")
@gate("session-acl", kind="conversation")  # write
def stop_session_turn(request: HttpRequest, session_id: uuid.UUID):
    """Stop whatever this session is doing — the same stop as the web UI's button.
    Returns `cancelled` (an open turn was cancelled), `interrupted` (no turn was
    open, so the session's runner was asked to interrupt the agent) and `route`. A move kept
    until this turn ends (`transfer`, `after_turn`) is dropped too."""
    # Cancelling turns alone is not a stop: an agent/project turn is already DONE
    # once its prompt is delivered, so there may be nothing to cancel while the
    # agent works on. control.stop_session is the one stop the websocket uses too:
    # turns first, then the session interrupt.
    session = _session_or_404(request, session_id, write=True)
    route = control.stop_session(session, by=control.person_name(request.user), user=request.user)
    return {"cancelled": route == "turns", "interrupted": route == "session", "route": route}


def _ring_prepare(session) -> None:
    """A conversation opened on a site's page: its runner may get ready now (`harness.prepare`)."""
    from django.db import transaction  # noqa: PLC0415 — one caller

    from apps.harness import prepare  # noqa: PLC0415 — harness imports this app

    transaction.on_commit(lambda: prepare.ring(session))
