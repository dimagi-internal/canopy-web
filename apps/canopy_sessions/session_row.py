"""One session as a row of the session list (`SessionOut`): the shape every
list, detail and panel reads, built in one place."""
from __future__ import annotations

import uuid

from django.db.models import Prefetch, prefetch_related_objects

from django.contrib.auth import get_user_model

from apps.agents import app_entries
from apps.agents.models import Agent
from apps.common import redact
from apps.harness import claim_payload, clis, initiator, machine_names, provenance, sensitivity, whose_machine
from apps.harness import runner_requirements as rr
from apps.harness.models import Runner, RunnerFleet
from apps.tokens import kinds

from . import (
    access,
    cap_pause,
    channel_bindings,
    control,
    feed,
    ownership,
    serializers,
    session_state,
    staleness,
    team_mail,
    transcript_read,
)
from . import activity as session_activity
from .models import RunnerBinding, Session


def _runner_online(runner) -> bool | None:
    """Liveness of a session's bound runner, or None when there is no binding."""
    if runner is None:
        return None
    return runner.live_status == Runner.ONLINE


def _runner_signed_out(runner, session) -> bool:
    """The bound box cannot run this conversation's agent CLI: its login for it is
    gone (`harness.clis.reported`). A conversation with no CLI yet reads Claude Code's."""
    if runner is None:
        return False
    report = clis.reported(runner).get(session.cli or clis.CLAUDE_CODE)
    return report is not None and not report.signed_in


def _runner_status(runner) -> str | None:
    """The bound runner's live_status verbatim — see SessionOut.runner_status.

    Read from the same property `_runner_online` derives its bool from, so the
    two can never disagree about a runner (one says offline, the other online).
    """
    return None if runner is None else runner.live_status


def _requested_runner_name(session: Session) -> str | None:
    """The name of the runner a not-yet-bound chat was started on (the stash
    `create_session` leaves for its first send), so a list can say where it will
    run before it has. Only unbound chats with a choice pay the lookup."""
    meta = session.metadata or {}
    rid = meta.get("requested_runner_id")
    if not rid:
        return None
    if fid := meta.get("requested_fleet_id"):
        # Started on a fleet: it starts on the fleet, whichever machine takes it.
        try:
            uuid.UUID(str(fid))
        except ValueError:
            return None
        return RunnerFleet.objects.filter(pk=fid).values_list("name", flat=True).first()
    try:
        uuid.UUID(str(rid))
    except ValueError:
        return None
    return Runner.objects.filter(pk=rid).values_list("name", flat=True).first()


#: Columns a list row never reads (`session_out` and all it calls), left out of the list's read:
#: the session's page state, the agent's persona, description and runtime config, the runner's
#: health and egress, its fleet's keys and wraps. Prod's list read and JSON-decoded all of them for
#: ~300 sessions per organisation, an agent's or runner's once per session it backs. Read one of
#: these on the list path and take it off here in the same change, or every row pays a query for it
#: (tests/test_session_list_queries.py guards that).
LIST_DEFERRED_SESSION = ("page_state", "page_actions_available", "runner_binding__summary")
LIST_DEFERRED_AGENT = ("persona", "description", "runtime_secrets", "runtime_sources", "runner_preference")
LIST_DEFERRED_RUNNER = (
    "health", "mailboxes_readable", "refresh_before", "refresh_after", "egress_allow",
    "fleet__ecdh_public_jwk", "fleet__rsa_public_jwk", "fleet__vault_wraps", "fleet__routing",
    "fleet__in_service_since",
)


def slim_for_list(rows, *, reply: bool = False, related: bool = True):
    """`rows` (a list's queryset) read the way a page of `session_out` needs it.

    A few dozen agents and runners back hundreds of sessions, so each is read once by a prefetch
    rather than joined into every row and built again for every session it backs. Columns a row
    never reads stay behind (`LIST_DEFERRED_*`); the runner-reported tail is read only for the
    feed's reply (`transcript_read.last_reply_of`), so without `reply` it stays behind too.

    `related=False` leaves both to the caller: the runners to `prime_runners`, read once for every
    organisation's rows together, and the agents and the tail to `prime_agents` and `prime_tails`: a
    list ranks every open session and shows `limit` of them, and ranking reads neither."""
    rows = (
        rows.select_related(None).select_related("created_by", "handoff_to", "runner_binding")
        .defer(*LIST_DEFERRED_SESSION, *(() if reply and related else ("runner_binding__tail",)))
    )
    return rows.prefetch_related(_runner_prefetch(), *_agent_prefetches()) if related else rows


def _runner_prefetch() -> Prefetch:
    return Prefetch("runner_binding__runner", queryset=(
        Runner.objects.select_related("owner", "fleet", "fleet_tree").defer(*LIST_DEFERRED_RUNNER)))


def prime_runners(rows) -> list:
    """`rows` read by `slim_for_list(related=False)`, each binding given its runner, in one read."""
    rows = list(rows)
    prefetch_related_objects(rows, _runner_prefetch())
    return rows


def _agent_prefetches() -> tuple:
    agents = Agent.objects.defer(*LIST_DEFERRED_AGENT)
    return Prefetch("agent", queryset=agents), Prefetch("owner_agent", queryset=agents)


def prime_tails(rows) -> list:
    """`rows` read by `slim_for_list(related=False)`, each binding given its reported tail, in one
    read: whole conversations' ends, decoded for the rows shown and not for every row ranked."""
    rows = list(rows)
    bound = {b.pk: b for s in rows if (b := getattr(s, "runner_binding", None)) is not None}
    for pk, tail in RunnerBinding.objects.filter(pk__in=list(bound)).values_list("pk", "tail"):
        bound[pk].tail = tail
    return rows


def prime_agents(rows) -> list:
    """`rows` read by `slim_for_list(related=False)`, each given its agent and owner agent: one
    read of each for the rows shown, not for every row a list ranked."""
    rows = list(rows)
    prefetch_related_objects(rows, *_agent_prefetches())
    return rows


def mark_people_in(rows, viewer) -> list:
    """`rows`, each sensitive one told whether `viewer` is in it — one query for the
    page (`sensitivity.people_in`), not one per row in `session_out`."""
    rows = list(rows)
    sensitive = [s for s in rows if sensitivity.is_sensitive(s)]
    if sensitive:
        mine = sensitivity.people_in(sensitive, viewer)
        for s in sensitive:
            s._you_are_in_it = s.pk in mine
    return rows


def mark_started_by_you(rows, viewer) -> list:
    """`rows`, each told whether `viewer` started it (`access.started_by_you_among`) —
    once per page, not one walk up the parents per row in `session_out`."""
    rows = list(rows)
    mine = access.started_by_you_among(viewer, rows)
    for s in rows:
        s._started_by_you = s.pk in mine
    return rows


def mark_brain_only(rows, viewer) -> list:
    """`rows`, each told whether `viewer` reads it only through the brain's project leg
    (`access.brain_only_ids`) — two queries for the page, not two per row in `session_out`."""
    rows = list(rows)
    only = access.brain_only_ids(viewer, [s.pk for s in rows]) if viewer is not None else set()
    for s in rows:
        s._brain_only = s.pk in only
    return rows


def mark_transferable(rows, viewer) -> list:
    """`rows`, each told whether `viewer` may move it to another runner
    (`access.movable_ids`) — once per page, for the list's Transfer control."""
    rows = list(rows)
    mine = access.movable_ids(viewer, rows) if viewer is not None else set()
    for s in rows:
        s._can_transfer = s.pk in mine
    return rows


def mark_writable(rows, viewer) -> list:
    """`rows`, each told whether `viewer` may act in it (`access.writable_ids`) — once
    per page, for the feed's verdict (`feed.may_act`), not a role read per row."""
    rows = list(rows)
    mine = access.writable_ids(viewer, rows) if viewer is not None else set()
    for s in rows:
        s._writable = s.pk in mine
        if viewer is not None:
            s._writable_by = (viewer.pk, s._writable)  # `access.movable_ids` reads it for the same page
    return rows


def is_brain_only(session, viewer) -> bool:
    """Whether `viewer` reads `session` only through the brain's project leg: the page's mark
    (`mark_brain_only`) when there is one, else asked for this one row."""
    marked = getattr(session, "_brain_only", None)
    if marked is not None:
        return marked
    return viewer is not None and access.read_through_brain_only(viewer, session)


def _runner_fleet(runner) -> dict | None:
    """The fleet a session's bound runner is a machine of (`SessionRunnerFleetOut`),
    or None: what lets the session say "dimagi-fleet-1 · on 0728ee" and link to the
    machine. Read off the binding's CURRENT runner, so it follows a replacement."""
    if runner is None or not runner.fleet_id:
        return None
    fleet = runner.fleet
    return {"id": fleet.pk, "name": machine_names.fleet_name(runner), "workspace": fleet.workspace_id,
            "instance_id": runner.instance_id,
            "tree": runner.fleet_tree.workspace_id if runner.fleet_tree_id else fleet.workspace_id}


def _session_model(session, runner) -> str:
    """The model a bound conversation runs on, "" when unbound. The one it holds
    from its first claim wins (`Session.cli_model`, what every later claim sends);
    else a model its agent names; else what the box reports, since a session a
    person started on their own machine runs the box's setting; else the server
    default every claim sends (`claim_payload.start_model`). A cloud box reports
    none: it only runs claimed turns."""
    if runner is None:
        return ""
    if session.cli_model:
        return session.cli_model
    cli = session.cli or "claude-code"
    agent = session.agent if session.agent_id else None
    named = (agent.cli_models or {}).get(cli) if agent else None
    reported = (runner.capabilities or {}).get("claude_model")
    return str(named or reported or claim_payload.start_model(None, cli))[:64]


def session_out(session: Session, *, reply: bool = False, viewer=None) -> dict:
    binding = getattr(session, "runner_binding", None)  # reverse 1:1 -> None when absent
    waiting_on_you = serializers.pending_menu(session) is not None
    last_reply, agent_spoke_last = transcript_read.last_reply_of(session, binding) if reply else ("", False)
    # The reply is whole (untrimmed), so carry it only where the feed renders it:
    # sessions where it is the person's turn. That is what bounds the payload.
    if not (agent_spoke_last or waiting_on_you):
        last_reply = ""
    runner = binding.runner if (binding and binding.runner_id) else None
    # What it is doing right now — the one resolver (`session_state`), which a
    # cloud session's in-flight turn answers as well as a laptop's engine flag.
    in_flight = session_state.turn_in_flight(session, binding)
    running = in_flight or session_state.engine_running(binding)
    turn_mode = getattr(session, "_turn_mode", None) or ""
    turn_origin = getattr(session, "_turn_origin", None) or ""
    # Whose machine it is on is told to its owner and the workspace's operators only
    # (`whose_machine`); the viewer's operator workspaces are read once per request.
    sees_whose = whose_machine.sees_whose(viewer, session.workspace_id, runner)
    # The supervisor feed's verdict for THIS caller — the one rule, which the
    # pushes ask too (canopy_sessions.feed). Only when the feed asked (`reply`).
    # Whose move it is, for THIS caller (`feed.attention`) — the one verdict /ide, the
    # session panel, the supervisor feed and the pushes all read. Only on a list read with
    # `reply`: it needs who spoke last, which is what that read loads.
    attention = (
        feed.attention(feed.facts_of(
            session, binding, waiting_on_you=waiting_on_you, agent_spoke_last=agent_spoke_last,
            in_flight=in_flight, engine_running=running and not in_flight,
        ))
        if reply
        else None
    )
    feed_status = feed.on_feed(viewer, session, attention) if attention and viewer is not None else ""
    # The name a human recognises for a runner-bound session is the emdash
    # task (what they see in emdash), not a thread_key hash a fallback title
    # may have captured. Web chats keep their own title. Web-origin sessions
    # also prefer their own title once set (e.g. the server-side auto-titler)
    # over a bound session_key, since a web chat's binding is an execution
    # detail, not the identity the human gave the conversation.
    #
    # A runner session keeps its own title too, unless that title is still the
    # thread_key fallback the rule above exists to hide. The key is only a better
    # name when it IS a name: a laptop's emdash task is, but a cloud runner's key
    # is a Claude session UUID, which would hide a real title ("Daily turn", set
    # by record-session) behind a UUID.
    is_fallback = (
        session.origin == Session.ORIGIN_RUNNER
        and binding is not None
        and session.title == binding.thread_key
    )
    prefer_own = bool(session.title) and not is_fallback
    sensitive = sensitivity.is_sensitive(session)
    row = {
        "id": session.id,
        "agent_slug": session.agent.slug if session.agent_id else None,
        "project": session.project,
        "workspace": session.workspace_id,
        "title": (
            session.title
            if prefer_own
            else ((binding.session_key if (binding and binding.session_key) else "") or session.title)
        ),
        "status": session.status,
        # The workspace app this conversation belongs to ("<workspace>/<key>"): stamped by the
        # server when canopy's own panel on that app's page started it, "" otherwise.
        "workspace_app": app_entries.session_app(session),
        "content_deleted_at": session.content_deleted_at,
        "opening": transcript_read.opening_of(session),
        "origin_resource": session.origin_resource,
        "created_at": session.created_at,
        # When it last DID something (binding > newest message > created).
        "last_activity_at": transcript_read.last_activity_at(session, binding),
        # --- liveness: one shape, computed from the binding ---
        "origin": session.origin,
        "running": running,
        # A turn that drives it is claimed or running on a reachable runner: a run is in
        # flight however quiet it is (one long tool call), so a list never reads it as
        # stalled. `running` without it is the engine's flag alone.
        "turn_in_flight": in_flight,
        # What kind of running (session_state's docstring): messages waiting behind
        # it, and the subagents it has working.
        "queued_turns": session_state.queued_turns(session),
        "subagents_running": session_state.subagents_running(binding, running=running),
        "runner_name": runner.name if runner else None,
        "runner_id": runner.id if runner else None,
        # The macOS user@host the live session belongs to — two laptop logins are
        # two runners told apart by this, so it names WHICH login on a shared box.
        "runner_host": binding.host if binding and sees_whose else "",
        "runner_location": runner.location if runner else None,
        "runner_fleet": _runner_fleet(runner),
        "runner_owner_name": runner.owner_name() if sees_whose else "",
        "requested_runner_name": None if runner else _requested_runner_name(session),
        # The emdash project its worktree lives under: the binding's reported one,
        # else the session's own (repo for a project chat, agent slug for an agent
        # chat). What /ide groups by — `project` is blank on every agent chat.
        "emdash_project": (binding.emdash_project if binding else "") or session.emdash_project,
        # See SessionOut.runner_online: an embedder's delegated user cannot list
        # runners, so the session payload is where they learn their bound runner
        # went away. None when unbound — nothing to be offline.
        "runner_online": _runner_online(runner),
        "runner_status": _runner_status(runner),
        # Why it stayed on a laptop parked at its usage cap when the rest moved (`cap_pause`).
        "held_why": cap_pause.held_why(session, runner),
        "runner_signed_out": _runner_signed_out(runner, session),
        # The model this conversation runs on (`opus[1m]`): how the chat's context
        # meter sizes the window, since the transcript never records the `[1m]`.
        "runner_model": _session_model(session, runner),
        "session_key": binding.session_key if binding else "",
        # The agent CLI this conversation runs on (`harness.clis`); "" until its first claim.
        "cli": session.cli,
        "transferring": staleness.is_transferring(binding),
        # Is this session blocked on a human? A bool on the LIST (the menu
        # itself rides the detail read) — a list carrying every session's full
        # dialog would pay for N sets of options to render one badge each.
        # Without it a waiting agent and an idle one look identical.
        "waiting_on_you": waiting_on_you,
        "close_error": binding.close_error if binding else "",
        "close_error_at": binding.close_error_at if binding else None,
        # Which of close_session's two branches a close takes — what a delete
        # confirm must name (an emdash task, or only this session).
        "runner_reported": control.is_runner_reported(binding),
        # Is a requested full-history ship still outstanding? Exact, so the
        # client need not guess: a fixed wait reads too early, and polling until
        # rows GROW never ends on an already-complete session. The runner clears
        # this flag when it ships the final chunk, so it answers "is anything
        # still coming?" directly instead of inferring it from an absence.
        "backfill_pending": bool(binding and binding.backfill_requested),
        "notify_every_completion": session.notify_every_completion,
        "sensitive": sensitive,
        # A list reads who is in which once per page (`mark_people_in`).
        "you_are_in_it": ((session._you_are_in_it if hasattr(session, "_you_are_in_it")
                           else sensitivity.is_conversation_person(session, user=viewer))
                          if sensitive else None),
        # May the viewer move it to another runner (`access.may_move`): anyone who may
        # write in it, or an admin of its box. A list reads it once per page
        # (`mark_transferable`); without a viewer, nobody.
        "can_transfer": (session._can_transfer if hasattr(session, "_can_transfer")
                         else viewer is not None and access.may_move(viewer, session)),
        "started_by_name": _started_by_name(session),
        "started_by_you": (session._started_by_you if hasattr(session, "_started_by_you")
                           else viewer is not None and session.pk in access.started_by_you_among(viewer, [session])),
        "started_by_you_is_about": getattr(viewer, "email", "") or "",
        "runner_requirements": sorted(rr.requirements_of_session(session)),
        "last_reply": last_reply,
        "agent_spoke_last": agent_spoke_last,
        "turn_mode": turn_mode,
        "turn_origin": turn_origin,
        "bundle": team_mail.bundle_of(session),
        "turn_runner_name": getattr(session, "_turn_runner_name", None) or None,
        "feed_status": feed_status,
        "attention": attention,
        "handback": session.handback,
        "close_when_finished": session.close_when_finished,
        "prompt_blocked": bool(getattr(session, "_prompt_blocked", False)),
        "created_by": session.created_by.email if session.created_by_id else None,
        "provenance": provenance.public(session.provenance),
        "parent_turn_id": session.parent_turn_id,
        "parent_session_id": session.parent_session_id,
        "parent_task": session.parent_task,
        "parent_claude_session": session.parent_claude_session,
        "relation": session.relation,
        "ownership": session.ownership,
        "handoff_to": session.handoff_to.email if session.handoff_to_id else None,
        "handoff_reason": session.handoff_reason,
        "owner_agent_slug": session.owner_agent.slug if session.owner_agent_id else None,
        "reap_state": session.reap_state,
        "reaped_at": session.reaped_at,
        "activity": session_activity.public(session.activity),
        # Where else the conversation is had (a Slack thread), from each channel's
        # own reader — canopy_sessions knows no channel (channel_bindings.py).
        **channel_bindings.of(session),
        # A private conversation is listed by what it is, never by what it says:
        # none of these is ever written with its words (`sensitivity.seal`), and a
        # list must not start reading them if that ever changes.
        **({"title": "", "opening": "", "last_reply": ""} if sensitive else {}),
        # Its task name is kept to recognise the task on the box (`content_deletion`), and
        # a task name can say what the session was about, so it is not served.
        **({"title": "", "session_key": ""} if session.content_deleted_at else {}),
    }
    return _brain_scrubbed(session, row, viewer)


#: What a row says of a session read only through the brain's project leg: its title, scrubbed, and
#: none of its words. The row is metadata, so listing it is not a read; opening it is
#: (`transcript_read.brain_redacted` scrubs the transcript and records the read).
BRAIN_ONLY_BLANKED = ("opening", "last_reply")


def _brain_scrubbed(session, row: dict, viewer) -> dict:
    """A reader who has this session only through the brain's project leg gets its title with secrets
    scrubbed and no opening or last reply (`BRAIN_ONLY_BLANKED`)."""
    if not is_brain_only(session, viewer):
        return row
    if isinstance(row.get("title"), str):
        row["title"] = redact.redact_text(row["title"])[0]
    for key in BRAIN_ONLY_BLANKED:
        if key in row:
            row[key] = ""
    return row


def started_by(session: Session, first_turn) -> dict:
    """`StartedByOut`: who started `session`. Whoever created it, else the asker of the first turn that drove it
    (what canopy recorded, as the info read's turn rows show it)."""
    asked = initiator.describe(first_turn) if first_turn is not None else {}
    by = session.created_by
    if by is None and asked.get("kind") == initiator.SYSTEM:
        return _pressed(first_turn, asked)
    # An agent signed in as a person (an act-as permission, a conversation's caller token) is the one who did it.
    as_person = by or (first_turn.initiator_user if first_turn is not None and not session.contact_id else None)
    if as_person is not None and (name := _acting_agent(session.provenance if by is not None else first_turn.provenance,
                                                        None if by is not None else first_turn)) is not None:
        return {"kind": "agent", "name": name, "for_name": control.person_name(as_person)}
    if by is None and not session.contact_id and first_turn is not None:
        by = first_turn.initiator_user
    agent = ownership.agent_of_login(by)
    if agent is not None or (by is None and asked.get("agent")):
        behind = (asked.get("on_behalf_of") or {}).get("user") or {}
        return {"kind": "agent", "name": agent.name if agent is not None else asked["agent"],
                "for_name": behind.get("name", "")}
    if by is not None:
        return {"kind": "person", "name": control.person_name(by)}
    if session.contact_id or asked.get("kind") == initiator.CONTACT:
        return {"kind": "visitor", "name": "a visitor"}
    return {}


def _acting_agent(provenance_: dict | None, turn=None) -> str | None:
    """The agent whose login signed in as a person to make what `provenance_` records, by name; None when the person
    did it. "" when it was an agent the record does not name: a chat with none in it, or a `turn` whose record this
    reader is not given (`turn_access.redact`), where how it was asked still says a person did not."""
    cred = (provenance_ or {}).get("credential") or {}
    kind = kinds.KINDS.get(cred.get("type"))
    if kind is None or not kind.speaks_for_a_turn:
        how = kinds.KINDS.get(turn.initiator_assurance) if turn is not None else None
        return "" if how is not None and how.speaks_for_a_turn else None
    agent = ownership.turn_agent(provenance.resolve_turn(cred.get("turn_id")))
    if agent is None and cred.get("acting_agent"):
        agent = Agent.objects.filter(slug=cred["acting_agent"]).first()
    return agent.name if agent is not None else cred.get("acting_agent") or ""


def _pressed(turn, asked: dict) -> dict:
    """Who started what canopy's scheduler ran: whoever pressed Run now, else canopy. `clicked_by` is in the turn's
    record, so a reader it is hidden from (`turn_access.redact`) is told what the schedule itself says."""
    set_up_by = (asked.get("user") or {}).get("name", "")
    prov = turn.provenance or {}
    pressed = prov.get("clicked_by") or ""
    user = get_user_model().objects.filter(email__iexact=pressed).first() if pressed else None
    agent = ownership.agent_of_login(user)
    name = agent.name if agent is not None else _acting_agent(prov) if user is not None else None
    if name is not None:
        return {"kind": "agent", "name": name, "for_name": set_up_by if agent is not None else control.person_name(user)}
    if user is not None:
        return {"kind": "person", "name": control.person_name(user)}
    return {"kind": "canopy", "for_name": set_up_by}


def _started_by_name(session: Session) -> str:
    """Who started it: a member's name, "a visitor" for a contact's; "" for a
    runner's or an agent's own. A name, never what they said."""
    if session.created_by_id:
        return control.person_name(session.created_by)
    return "a visitor" if session.contact_id else ""
