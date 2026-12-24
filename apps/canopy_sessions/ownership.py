"""Who drives a child session to done — one rule, one writer.

Every session an AGENT creates as a child (`relation` dispatch, `lineage.py`) is born
declaring one ownership mode, kept on `Session.ownership`:

* **managed** — AI-managed: an agent owns it and drives it to done, and when it finishes
  it REPORTS BACK to its parent (`lineage_api.report_back`; a close-out that did not is
  relayed for it, `lineage_api.relay_closeout`). It may outlive the parent turn that
  started it: the parent turn does not have to close it before it ends. The parent
  turn's agent (`Session.owner_agent`) is an editor of it (`access._managed_child_q`),
  so it can drive it, read its outcome and close it.
* **handoff** — made for a named person (`handoff_to`) to take over, with a one-line
  `handoff_reason`. It is on that person's attention list until closed
  (`canopy_sessions.attention`); the parent's duty ends at the handoff.
* **""** — no parent, or a row older than the rule. A person's own branch or fork of a
  session is born `handoff` to them (`born_of_person`): it is theirs.

`for_create` is the one check every create route asks before anything is written (REST
and MCP `create_session`, `POST /api/harness/turns/`): an agent's login creating a child
without a mode, or a handoff without a reason, is refused `ownership_required`, and the
spawn caps refuse `spawn_cap`. A person's and a parentless create are never refused for
leaving it out. A turn carries its declaration to the session its runner makes for it
(`adopt_from_turn`, from `harness.session_sync`).

`transition` is the one writer after birth (take over, hand off, hand back), and every
change is a `SessionOwnershipEvent` (who, from, to, why, when). The orphan reaper
(`reap`, on the off-request clock from `harness.sweeps`) judges a managed child by its
progress, never by its parent turn having ended: one with a turn in flight or recent
activity is working and is left alone; one that finished, reported back and is clearly
inert is archived; one that went quiet for `SESSION_ORPHAN_TTL` without reporting back is
an orphan (`orphans`) and is marked `needs_judgment` for a person or a conducting agent to
decide: uncertainty never closes.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from apps.agents.models import Agent
from apps.api.errors import TYPE_VALIDATION, ProblemError
from apps.harness import provenance, sensitivity, turn_asker
from apps.harness.models import Turn
from apps.harness.turn_agent_tokens import turn_agent as acting
from apps.workspaces import services as wsvc

from . import control, lineage, serializers, session_state, staleness, transcript_read
from .models import Session, SessionOwnershipEvent, SessionParticipant

logger = logging.getLogger(__name__)

MANAGED, HANDOFF = "managed", "handoff"
MODES = (MANAGED, HANDOFF)
REAPED, NEEDS_JUDGMENT, SETTLED = "reaped", "needs_judgment", "settled"
REAP_STATES = (REAPED, NEEDS_JUDGMENT, SETTLED)

#: Every refusal code (problem+json `error`) of session ownership and its housekeeping, in
#: one place: the two birth refusals, and the sweeps' (`housekeeping`).
OWNERSHIP_REQUIRED = "ownership_required"
SPAWN_CAP = "spawn_cap"
#: A run that would act while that sweep's kill switch is off (409).
REAPER_PAUSED = "reaper_paused"
SETTLE_PAUSED = "settle_paused"
#: A manual trigger by someone who may not run the housekeeping anywhere in scope (403).
NOT_OPERATOR = "not_operator"
#: What every `ownership_required` refusal names as the fix.
FIX = "`canopy agent dispatch --managed` or `--handoff --handoff-reason ...`"
REASON_MAX = 300
#: Why a person's own branch or fork is handed to them at birth.
BORN_REASON = {lineage.BRANCH: "you branched this", lineage.FORK: "you forked this"}
TAKE_OVER_REASON = "taken over"
#: The actor name the reaper's events carry.
REAPER = "canopy"
#: Canopy's own sweeps, as an event's `system` (served `system:<name>`).
SYS_REAPER, SYS_SETTLE, SYS_NUDGE = "reaper", "settle", "nudge"


class OwnershipRefused(ProblemError):
    """A create or a transition the ownership rule refuses: 422 with a stable `error` code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(422, "Session ownership refused", type_=TYPE_VALIDATION, detail=detail,
                         members={"error": code})
        self.code = code


@dataclass(frozen=True)
class Declared:
    """The ownership a new child is born with."""

    ownership: str = ""
    handoff_to: object = None
    handoff_reason: str = ""
    owner_agent: object = None

    def fields(self) -> dict:
        return {"ownership": self.ownership, "handoff_to": self.handoff_to,
                "handoff_reason": self.handoff_reason}


NONE = Declared()


# -- settings ----------------------------------------------------------------

def orphan_ttl() -> timedelta:
    return timedelta(seconds=int(getattr(settings, "SESSION_ORPHAN_TTL", 24 * 3600)))


def managed_cap() -> int:
    return int(getattr(settings, "SESSION_SPAWN_CAP_MANAGED_PER_TURN", 8))


def depth_cap() -> int:
    return int(getattr(settings, "SESSION_SPAWN_CAP_DEPTH", 3))


def handoff_stale() -> timedelta:
    return timedelta(seconds=int(getattr(settings, "SESSION_HANDOFF_STALE", 48 * 3600)))


# -- small readers -----------------------------------------------------------

def one_line(text) -> str:
    """A reason as stored: one line, whitespace collapsed, at most `REASON_MAX`."""
    return " ".join(str(text or "").split())[:REASON_MAX]


def agent_of_login(user):
    """The agent whose own login `user` is, or None for a person."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None

    return Agent.objects.filter(user_id=user.pk).first()


def turn_agent(turn):
    """The agent a turn runs as (its own, or its chat's); None for a project turn."""
    if turn is None:
        return None

    return acting(turn)


def requested(payload) -> dict:
    """The ownership keys a create payload names, on itself or on its `parent`; the
    payload's own win."""
    out: dict = {}
    for src in (getattr(payload, "parent", None), payload):
        for key in ("ownership", "handoff_to", "handoff_reason"):
            value = getattr(src, key, None) if src is not None else None
            if value not in (None, ""):
                out[key] = value
    return out


def _person(value, workspace_slug: str):
    """The active person `value` (a user id or an email) names, a member of
    `workspace_slug`; refused otherwise. Never an agent's login."""

    User = get_user_model()
    text = str(value).strip()
    person = (User.objects.filter(pk=int(text)).first() if text.isdecimal()
              else User.objects.filter(email__iexact=text, is_active=True).order_by("pk").first())
    if (person is None or not person.is_active or agent_of_login(person) is not None
            or not wsvc.is_member(person, workspace_slug)):
        raise OwnershipRefused(OWNERSHIP_REQUIRED, f"handoff_to {text!r} names no person in this "
                               "workspace: name a member by email or user id")
    return person


def _default_person(parent_turn, user):
    """Whom a handoff goes to when it names nobody: the person the parent turn works for
    (its verified asker, or the person an agent's chain carries), else the caller when
    the caller is a person."""
    if parent_turn is not None:

        person = turn_asker.accountable_person(parent_turn)
        if person is not None:
            return person
    if user is not None and getattr(user, "is_authenticated", False) and agent_of_login(user) is None:
        return user
    return None


def depth_of(session) -> int:
    """How many sessions stand above `session` (0 for a root), counted to one past the cap."""
    depth, seen, node = 0, set(), session
    while node is not None and node.parent_session_id and depth <= depth_cap() + 1:
        if node.parent_session_id in seen:
            break
        seen.add(node.parent_session_id)
        node = Session.objects.filter(pk=node.parent_session_id).only("pk", "parent_session_id").first()
        depth += 1
    return depth


def open_managed_children(parent_turn) -> int:
    """Managed children of `parent_turn` still open: its sessions not archived, and its
    dispatched turns not yet ended and with no session yet."""

    sessions = Session.objects.filter(parent_turn=parent_turn, ownership=MANAGED).exclude(
        status=Session.ARCHIVED).count()
    turns = Turn.objects.filter(parent_turn=parent_turn, ownership=MANAGED,
                                canopy_session__isnull=True, chat_session__isnull=True,
                                status__in=list(Turn.NON_TERMINAL)).count()
    return sessions + turns


# -- birth -------------------------------------------------------------------

def _refuse(code: str, detail: str, *, user, workspace_slug: str, agent=None):
    """Record the refusal (lineage-stats counts them) and raise it."""
    try:
        SessionOwnershipEvent.objects.create(
            workspace_id=workspace_slug, kind=SessionOwnershipEvent.REFUSED, code=code,
            agent_slug=(agent.slug if agent is not None else ""), reason=one_line(detail),
            actor=user if getattr(user, "is_authenticated", False) else None)
    except Exception:  # noqa: BLE001 — a record must never change the answer
        logger.exception("could not record an ownership refusal")
    raise OwnershipRefused(code, detail)


def for_create(user, *, parent, asked: dict, workspace_slug: str) -> Declared:
    """THE check before a child session (or the turn that will make one) is created.

    `parent` is the create's `parent` (payload or internal), resolved with the request's
    headers exactly as the creation will resolve it (`provenance.parent_fields`); `asked`
    is `requested(payload)`. Returns what the child is born with, or raises
    `OwnershipRefused`. Only an agent's own login is held to declaring a mode, and only for
    a child with a parent; only it meets the spawn caps."""

    fields, _record = provenance.parent_fields(parent, strict=True)
    parent_turn, parent_session = fields.get("parent_turn"), fields.get("parent_session")
    if parent_session is None and parent_turn is not None and parent_turn.canopy_session_id:
        parent_session = parent_turn.canopy_session
    has_parent = parent_turn is not None or parent_session is not None
    creator_agent = agent_of_login(user)
    mode = asked.get("ownership") or ""
    say = {"user": user, "workspace_slug": workspace_slug, "agent": creator_agent}
    if mode not in ("", *MODES):
        raise OwnershipRefused(OWNERSHIP_REQUIRED, f"ownership is `managed` or `handoff`: {FIX}")
    if not mode:
        if creator_agent is not None and has_parent:
            _refuse(OWNERSHIP_REQUIRED, "An agent's child session says who owns it: managed (an agent "
                    "drives it to done and it reports back here) or handoff (a named person takes it "
                    f"over, and why). Use {FIX}.", **say)
        return NONE
    # The parent turn's agent; an agent creating a child with no turn named owns it itself.
    owner = turn_agent(parent_turn) or creator_agent
    if creator_agent is not None and has_parent:
        if parent_session is not None and depth_of(parent_session) + 1 > depth_cap():
            _refuse(SPAWN_CAP, f"This child would be more than {depth_cap()} sessions deep "
                    "(SESSION_SPAWN_CAP_DEPTH): finish the work here, or hand it to a person.", **say)
        if mode == MANAGED and parent_turn is not None and open_managed_children(parent_turn) >= managed_cap():
            _refuse(SPAWN_CAP, f"This turn already has {managed_cap()} open managed children "
                    "(SESSION_SPAWN_CAP_MANAGED_PER_TURN): let one finish and report back, close one, "
                    "or hand one off first.", **say)
    if mode == MANAGED:
        if owner is None:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "`managed` is for a child an agent's turn drives: "
                                   f"name that turn as `parent`, or hand it to a person. Use {FIX}.")
        return Declared(MANAGED, owner_agent=owner)
    reason = one_line(asked.get("handoff_reason"))
    if not reason:
        _refuse(OWNERSHIP_REQUIRED, "A handoff says in one line why that person takes it over "
                f"(handoff_reason). Use {FIX}.", **say)
    target = asked.get("handoff_to")
    person = _person(target, workspace_slug) if target not in (None, "") else _default_person(parent_turn, user)
    if person is None:
        raise OwnershipRefused(OWNERSHIP_REQUIRED, "No person could be worked out for this handoff from "
                               "its parent turn: name them with handoff_to (an email).")
    return Declared(HANDOFF, person, reason, owner)


def check_spec(spec: dict, *, user, workspace_slug: str) -> None:
    """A deferred turn an agent files on a card (`on_approve[]`, `harness.dispatch`) says
    who owns the session it will make, as a dispatch does: an agent's login leaving
    `ownership` out, or a handoff with no reason, is refused here, when the card is filed."""
    mode = spec.get("ownership") or ""
    say = {"user": user, "workspace_slug": workspace_slug, "agent": agent_of_login(user)}
    if not mode:
        if say["agent"] is not None:
            _refuse(OWNERSHIP_REQUIRED, "Each on_approve turn says who owns the session it makes: "
                    f"`ownership: managed` or `handoff` with a handoff_reason. Use {FIX}.", **say)
        return
    if mode == HANDOFF:
        if not one_line(spec.get("handoff_reason")):
            _refuse(OWNERSHIP_REQUIRED, "A handoff says in one line why that person takes it over "
                    f"(handoff_reason). Use {FIX}.", **say)
        if spec.get("handoff_to") not in (None, ""):
            _person(spec["handoff_to"], workspace_slug)


def for_spec(spec, *, parent_turn, sender_agent, approver, workspace_slug: str) -> Declared:
    """What the session an approved card's turn makes is born with: the spec's own
    declaration (`check_spec` held it when it was filed). A managed child is its parent
    turn's agent's (else the card's agent's); a handoff names its person, else the
    person who approved the card, else the person the parent turn works for. A spec filed
    before the rule declares nothing."""
    mode = getattr(spec, "ownership", "") or ""
    if mode == MANAGED:
        return Declared(MANAGED, owner_agent=turn_agent(parent_turn) or sender_agent)
    if mode != HANDOFF:
        return NONE
    target = getattr(spec, "handoff_to", None)
    person = None
    if target not in (None, ""):
        try:
            person = _person(target, workspace_slug)
        except OwnershipRefused:
            person = None
    if person is None and approver is not None and agent_of_login(approver) is None:
        person = approver
    if person is None:
        person = _default_person(parent_turn, None)
    if person is None:
        return NONE
    return Declared(HANDOFF, person, one_line(getattr(spec, "handoff_reason", "")) or "handed to you",
                    turn_agent(parent_turn) or sender_agent)


def born_of_person(relation: str, created_by) -> Declared:
    """A person's own branch or fork of a session is handed to them at birth."""
    if relation in BORN_REASON and created_by is not None and agent_of_login(created_by) is None:
        return Declared(HANDOFF, created_by, BORN_REASON[relation], None)
    return NONE


def _join(session: Session, person) -> None:
    """The person a session is handed to can work in it (an editor row, never a demotion)."""
    if person is None:
        return
    row, made = SessionParticipant.objects.get_or_create(
        session=session, user=person, defaults={"role": SessionParticipant.EDITOR})
    if not made and row.role == SessionParticipant.VIEWER:
        row.role = SessionParticipant.EDITOR
        row.save(update_fields=["role"])


def _log(session: Session, kind: str, *, before: str, actor=None, reason: str = "",
         system: str = "") -> None:
    person = actor if getattr(actor, "is_authenticated", False) else None
    SessionOwnershipEvent.objects.create(
        session=session, workspace_id=session.workspace_id, kind=kind,
        agent_slug=session.owner_agent.slug if session.owner_agent_id else "",
        from_ownership=before, to_ownership=session.ownership,
        handoff_to=session.handoff_to if session.ownership == HANDOFF else None,
        reason=one_line(reason), actor=person, system="" if person is not None else system)


def actor_name(e) -> str:
    """Who an event names: an agent's slug, a person's email, or `system:<sweep>` (an event
    with neither was the reaper's, from before the sweeps were named)."""
    if e.actor_id:
        actor_agent = agent_of_login(e.actor)
        return actor_agent.slug if actor_agent is not None else e.actor.email
    return f"system:{e.system or SYS_REAPER}"


def stamp(session: Session, declared: Declared) -> None:
    """Set a NEW session's ownership columns from `declared` (before its first save)."""
    if not declared.ownership:
        return
    session.ownership = declared.ownership
    session.handoff_to = declared.handoff_to
    session.handoff_reason = declared.handoff_reason
    if declared.owner_agent is not None:
        session.owner_agent = declared.owner_agent


def born(session: Session, *, actor=None) -> None:
    """After a new child's first save: its birth in the log, and its handoff person in it."""
    if not session.ownership:
        return
    if session.ownership == HANDOFF:
        _join(session, session.handoff_to)
    _log(session, SessionOwnershipEvent.CREATED, before="", actor=actor, reason=session.handoff_reason)


def adopt_from_turn(session: Session, turn) -> bool:
    """The session a runner made for `turn` takes the ownership the turn was enqueued
    with, when it has none yet. Returns whether anything changed."""
    if session is None or turn is None or not turn.ownership or session.ownership:
        return False
    session.ownership = turn.ownership
    session.handoff_to_id = turn.handoff_to_id
    session.handoff_reason = turn.handoff_reason
    parent = turn.parent_turn if turn.parent_turn_id else None
    owner = turn_agent(parent)
    session.owner_agent = owner
    if not session.parent_turn_id and parent is not None:
        session.parent_turn = parent
    session.save(update_fields=["ownership", "handoff_to", "handoff_reason", "owner_agent",
                                "parent_turn", "updated_at"])
    born(session, actor=turn.enqueued_by or turn.initiator_user)
    return True


# -- after birth -------------------------------------------------------------

def transition(session: Session, *, user, to: str, handoff_to=None, reason: str = "") -> str:
    """Take over, hand off or hand back — the one writer of a session's ownership after
    birth. Returns the event kind it logged ("" for a no-op). The caller has write in
    `session` (`access.can_write`), except a hand back, which is the handoff person's.

    * take over — `handoff` to yourself, from a `managed` child;
    * hand off — `handoff` to a named person (default: the person the parent turn works
      for) with a reason;
    * hand back — `managed`, by the person it was handed to, to its parent agent."""
    if session.status == Session.ARCHIVED:
        raise OwnershipRefused(OWNERSHIP_REQUIRED, "this session is closed; its ownership no longer changes")
    before = session.ownership
    reason = one_line(reason)
    if to == MANAGED:
        if session.owner_agent_id is None:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "no agent's turn started this session, so there is "
                                   "nobody to hand it back to")
        if before == MANAGED:
            return ""
        if session.handoff_to_id != user.pk:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "only the person it was handed to can hand it back")
        session.ownership, session.handoff_to, session.handoff_reason = MANAGED, None, ""
        kind = SessionOwnershipEvent.HAND_BACK
    elif to == HANDOFF:
        person = _person(handoff_to, session.workspace_id) if handoff_to not in (None, "") else None
        if person is None and agent_of_login(user) is None:
            person = user
        if person is None:
            person = _default_person(session.parent_turn if session.parent_turn_id else None, user)
        if person is None:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "name the person to hand it to: handoff_to (an email)")
        taking = person.pk == user.pk
        if not reason:
            if not taking:
                raise OwnershipRefused(OWNERSHIP_REQUIRED, "a hand off says in one line why that person: reason")
            reason = TAKE_OVER_REASON
        if before == HANDOFF and session.handoff_to_id == person.pk and session.handoff_reason == reason:
            return ""
        session.ownership, session.handoff_to, session.handoff_reason = HANDOFF, person, reason
        kind = SessionOwnershipEvent.TAKE_OVER if person.pk == user.pk else SessionOwnershipEvent.HAND_OFF
    else:
        raise OwnershipRefused(OWNERSHIP_REQUIRED, "ownership is `managed` or `handoff`")
    session.reap_state = ""
    with transaction.atomic():
        session.save(update_fields=["ownership", "handoff_to", "handoff_reason", "reap_state", "updated_at"])
        if session.ownership == HANDOFF:
            _join(session, session.handoff_to)
        _log(session, kind, before=before, actor=user, reason=reason)
    return kind


def note_closed(session: Session, user) -> None:
    """A child was closed or archived by someone: the log says who (lineage-stats tells
    a close by the parent's own agent from anyone else's). Never raises."""
    if not session.ownership:
        return
    try:
        _log(session, SessionOwnershipEvent.CLOSED, before=session.ownership, actor=user)
    except Exception:  # noqa: BLE001
        logger.exception("could not log the close of %s", session.pk)


def log_of(session: Session) -> list[dict]:
    """The session's ownership log, oldest first, as the API serves it."""
    out = []
    for e in session.ownership_events.select_related("actor", "handoff_to").order_by("at", "pk"):
        out.append({
            "kind": e.kind, "at": e.at, "from_ownership": e.from_ownership, "to_ownership": e.to_ownership,
            "handoff_to": e.handoff_to.email if e.handoff_to_id else None, "reason": e.reason,
            "actor": actor_name(e),
        })
    return out


# -- the list's filters --------------------------------------------------------

def unparented_q() -> Q:
    """An open managed child its parent turn no longer drives (that turn is over, or gone).
    Only a reaper candidate: a managed child outlives its parent turn by design."""

    return (Q(ownership=MANAGED) & ~Q(status=Session.ARCHIVED)
            & (Q(parent_turn__isnull=True) | Q(parent_turn__status__in=list(Turn.TERMINAL))))


def _in_flight():
    """Under a Session queryset: a turn driving it that is queued, running or waiting."""
    return staleness.driving_turns().filter(status__in=list(Turn.NON_TERMINAL))


def with_last_turn(rows):
    """Annotate `_last_turn`: when the newest turn driving each session was created."""
    return rows.annotate(_last_turn=Subquery(
        staleness.driving_turns().order_by("-created_at").values("created_at")[:1]))


def reported_q() -> Q:
    """Under `with_last_turn`: it reported back as finished after its last turn started."""
    return Q(reported_back_at__isnull=False) & (
        Q(_last_turn__isnull=True) | Q(reported_back_at__gte=F("_last_turn")))


def orphans(rows, now=None):
    """Of `rows`: the managed children that went inert without reporting back — open, their
    parent turn over (or gone), no turn on them in flight, quiet at least `SESSION_ORPHAN_TTL`,
    and no report back since their last turn started. A child still working (a turn in
    flight, recent activity) or one that finished and reported back is not an orphan,
    however long ago its parent turn ended. The list's `orphaned=true` and lineage-stats."""
    now = now or timezone.now()
    rows = with_last_turn(transcript_read.with_activity(rows.filter(unparented_q())))
    return (rows.exclude(Exists(_in_flight())).filter(_activity__lt=now - orphan_ttl())
            .exclude(reported_q()))


def has_reported(session: Session) -> bool:
    """Whether `session` reported back as finished after its last turn started."""
    if session.reported_back_at is None:
        return False
    last = staleness.driving_turns_of(session).order_by("-created_at").values_list("created_at", flat=True).first()
    return last is None or session.reported_back_at >= last


# -- the orphan reaper -------------------------------------------------------

REAP_BATCH = 200


#: What `classify` says of a session: clearly done, done but its last reply asks a person
#: something, or not sure (anything it cannot read for certain).
INERT, ASKS, UNSURE = "inert", "asks", "unsure"


#: How much of a reply's end is read for an ask: a turn report's "waiting on you" section often
#: sits above a short footer, so 400 characters missed it.
ASK_TAIL = 1500

#: A line that waits on a person WITHOUT a question mark — the fleet's own status line
#: (agent-core/turn.md: "⏸ … waiting on you for: …") and the plain phrasings agents use for an
#: approval, a decision or an unsent draft. Missing these closed sessions holding a decision.
_ASK_PHRASES = re.compile(
    r"waiting on you\b|waiting for you\b|⏸|needs? your\b|need you\b|awaiting your\b|your (?:call|go|ok|yes|pick|"
    r"decision|approval|sign-?off|review)\b|\bapprov(?:e|al)\b|\bdecide\b|\bconfirm\b|"
    r"(?:not|never) (?:yet )?sent\b|\bunsent\b|drafted but\b|"
    r"\bfor (?:[\w-]+'s |your )?owner\b|\byou can choose\b|\bchoose between\b|\bif [^.\n]{0,40} should\b",
    re.IGNORECASE,
)
#: …unless the line says there is nothing: "Waiting on you: nothing", "Decisions: none".
_NOTHING = re.compile(r"[:—-]\s*(?:nothing|none|n/?a|no(?:thing)? (?:pending|needed|open))\b|"
                      r"\bnothing (?:needs|is waiting on) you\b|\bno (?:decisions?|approvals?) (?:needed|pending)\b",
                      re.IGNORECASE)


def _asking_lines(text: str) -> list[str]:
    """The lines of a reply's tail that ask a person something, in reply order. The tail's
    first line is dropped when the cut landed mid-line (it would quote half a sentence)."""
    whole = (text or "").strip()
    tail = whole[-ASK_TAIL:]
    lines = tail.splitlines()
    if len(whole) > ASK_TAIL and lines and not whole[-ASK_TAIL - 1:-ASK_TAIL].endswith("\n"):
        lines = lines[1:]
    out = []
    for ln in lines:
        if not ln.strip() or _NOTHING.search(ln):
            continue
        if "?" in ln or _ASK_PHRASES.search(ln):
            out.append(ln)
    return out


#: Which asking line names the ask best, strongest first: the fleet's own status line, then
#: an explicit "waiting on / needs your" line, then a question, then any other phrasing.
_STATUS_LINE = re.compile(r"⏸|waiting on you for\b", re.IGNORECASE)
_DIRECT = re.compile(r"waiting on you\b|needs? your\b|your (?:call|go|ok|yes|pick|decision|approval|review)\b|"
                     r"\bfor (?:[\w-]+'s |your )?owner\b|\byou can choose\b|\bchoose between\b", re.IGNORECASE)


def _best_asking_line(lines: list[str]) -> str:
    for test in (_STATUS_LINE.search, _DIRECT.search, lambda ln: "?" in ln):
        hits = [ln for ln in lines if test(ln)]
        if hits:
            return hits[-1]
    return lines[-1]


def _asks_something(text: str) -> bool:
    return bool(_asking_lines(text))


def asking_line(text: str) -> str:
    """The line of a reply that asks — the last one with a question mark or a waiting-on-you
    phrase in its tail — as one line of at most `REASON_MAX`."""
    lines = _asking_lines(text)
    if not lines:
        return one_line((text or "")[-400:]) or "it asks you something"
    best = _best_asking_line(lines)
    owners = _owner_lines((text or "").strip()[-ASK_TAIL:])
    if len(owners) > 1 and _owner_lines(best):
        # A caller's reply that left more than one `For <Agent>'s owner:` line (its ask, then
        # a note about a fault) hands the person all of them, first first: the last alone
        # was often the fault note, and the ask itself never reached anyone.
        return one_line(" / ".join(owners)) or "it asks you something"
    if _is_heading(best):
        # "**Needs your go**" / "You can choose between two options:" — the ask is what follows.
        rest = (text or "").strip()[-ASK_TAIL:].splitlines()
        at = max(i for i, ln in enumerate(rest) if ln == best)
        follow = [ln.strip() for ln in rest[at + 1:] if ln.strip()][:2]
        best = " ".join([best.strip().strip("*").rstrip(":").strip() + ":"] + follow)
    return one_line(best) or "it asks you something"


def _owner_lines(text: str) -> list[str]:
    """The `For <Agent>'s owner:` lines in `text`, normalised, in reply order."""
    from canopy_transcript.owner_ask import find_all  # noqa: PLC0415 — one parser for the line

    return find_all(text)


def _is_heading(line: str) -> bool:
    bare = line.strip().strip("*#").strip()
    return len(bare) < 45 and (line.strip().endswith(":") or line.strip().startswith(("**", "#")))


def task_held_by(turn):
    """The agent task (`apps.agent_tasks`) `turn` was started to answer, or None."""
    from apps.agents import agent_ask  # noqa: PLC0415 — only a session being judged pays for it

    return agent_ask.task_of(turn, turn.acting_agent)


def last_agent_reply(session: Session) -> str:
    """The session's last reply when an agent wrote it and it can be read, else ""."""
    if sensitivity.is_sensitive(session):
        return ""
    rows = transcript_read.with_last_reply(Session.objects.filter(pk=session.pk))
    text, agent_last = transcript_read.last_reply_of(rows.first() or session, getattr(session, "runner_binding", None))
    return (text or "") if agent_last else ""


#: `unsettled`'s answer for a session no turn ever drove.
NO_TURN = "no turn of it to judge by"


def unsettled(session: Session) -> tuple[str, Turn | None]:
    """`(why, last turn)`: why this session cannot be judged finished whatever its words say (private, a dialog up,
    running, a turn queued, its last turn not done, its agent task open), or `("", last turn)`."""
    if sensitivity.is_sensitive(session):
        return "a private conversation: canopy does not judge its words", None
    binding = getattr(session, "runner_binding", None)
    if serializers.pending_menu(session) is not None:
        return "a dialog is waiting", None
    if session_state.is_running(session, binding):
        return "it is running", None
    if binding is not None and (binding.pending_answer or binding.close_error):
        return "an answer or a close is pending on its box", None
    turns = staleness.driving_turns_of(session)
    if turns.filter(status__in=list(Turn.NON_TERMINAL)).exists():
        return "a turn on it is queued or running", None
    last = turns.order_by("-created_at").first()
    if last is None:
        return NO_TURN, None
    if last.status != Turn.DONE:
        return f"its last turn ended {last.status}", last
    task = task_held_by(last)
    if task is not None and task.status in task.OPEN:
        return "its agent task is still open", last
    return "", last


def last_words(session: Session) -> tuple[str, bool]:
    """`(text, whether an agent said it)` of the session's last reply."""
    rows = transcript_read.with_last_reply(Session.objects.filter(pk=session.pk))
    return transcript_read.last_reply_of(rows.first() or session, getattr(session, "runner_binding", None))


def classify(session: Session, *, empty_is_inert: bool = True) -> tuple[str, str]:
    """`(verdict, why)` for a session nobody is driving. INERT: nothing running or queued,
    no dialog waiting, its last turn finished cleanly, and its last reply (an agent's)
    asks nothing. ASKS: all of that, but the last reply asks something (`why` is the asking
    line). UNSURE: anything else, including what this cannot read for certain (a sensitive
    conversation's words, an unreadable reply). A session with no turn and no message is
    INERT unless `empty_is_inert` is off."""
    busy, last = unsettled(session)
    if busy:
        if last is None and busy == NO_TURN and empty_is_inert and not session.messages.exists():
            return INERT, "no turn and no message"
        return UNSURE, busy
    task = task_held_by(last)
    text, agent_last = last_words(session)
    if task is not None:
        # The answer went to whoever asked, as the task's result, or the ask is over: its closing words wait on
        # nobody, unless they name something for the agent's owner.
        owners = _owner_lines(text or "") if agent_last else []
        return (ASKS, one_line(" / ".join(owners))) if owners else (INERT, f"its agent task is {task.status}")
    if not agent_last or not text:
        return UNSURE, "its last reply is not an agent's, or could not be read"
    if _asks_something(text):
        return ASKS, asking_line(text)
    return INERT, "its last turn is done and its last reply asks nothing"


def inert(session: Session) -> bool:
    """Whether a managed child is CLEARLY done (`classify` says INERT)."""
    return classify(session)[0] == INERT


@dataclass
class Row:
    """One session a sweep looked at, and what it did or (in a dry run) would do."""

    session: Session
    action: str
    why: str


#: Why the reaper did what it did, as its rows and events say.
WHY_REPORTED = "finished and reported back: closed"
WHY_SILENT = "went quiet without reporting back to its parent: close it, hand it off, or report back"
WHY_UNSURE = "reported back, but not clearly done after SESSION_ORPHAN_TTL: close it or hand it off"


def reap(now=None, *, dry_run: bool = False, session_ids=None, ignore_ttl: bool = False,
         workspace_slugs=None, actor=None) -> list[Row]:
    """The managed-child reaper, judging each by its progress — never by its parent turn
    having ended. A candidate is managed, open, not yet decided, its parent turn over (or
    gone), and with no turn in flight; a child still working is never one.

    * reported back as finished since its last turn started, and clearly inert → archived,
      `reaped`, at once (no idle window: it said it is done);
    * reported back but not clearly inert, quiet `SESSION_ORPHAN_TTL` → `needs_judgment`
      (before that, left alone);
    * quiet `SESSION_ORPHAN_TTL` without reporting back (an orphan, `orphans`) →
      `needs_judgment`, however inert it looks: work nobody heard the end of is a decision.

    Never closes on doubt (an error while reading is a judgment). `ignore_ttl` drops the
    idle window. The clock (`harness.sweeps`) and the manual trigger
    (`housekeeping.run_reaper`) both call this; `dry_run` decides and writes nothing;
    `session_ids` / `workspace_slugs` narrow it; `actor` is who ran it by hand (None: the
    reaper's own clock). Returns a row per session it decided."""

    now = now or timezone.now()
    cutoff = now - orphan_ttl()
    rows = with_last_turn(transcript_read.with_activity(
        Session.objects.filter(unparented_q(), reap_state="").exclude(Exists(_in_flight()))))
    if not ignore_ttl:
        rows = rows.filter(Q(_activity__lt=cutoff) | reported_q())
    if session_ids is not None:
        rows = rows.filter(pk__in=list(session_ids))
    if workspace_slugs is not None:
        rows = rows.filter(workspace_id__in=list(workspace_slugs))
    rows = rows.select_related("owner_agent", "agent", "runner_binding__runner").order_by("_activity")[:REAP_BATCH]
    out: list[Row] = []
    for session in rows:
        quiet = ignore_ttl or session._activity < cutoff
        reported = session.reported_back_at is not None and (
            session._last_turn is None or session.reported_back_at >= session._last_turn)
        done = False
        if reported:
            try:
                done = inert(session)
            except Exception:  # noqa: BLE001 — doubt is a judgment, never a close
                logger.exception("reaper could not classify %s", session.pk)
        if not done and not quiet:
            continue  # reported back, not clearly done yet: give it the window
        state = REAPED if done else NEEDS_JUDGMENT
        why = WHY_REPORTED if done else (WHY_UNSURE if reported else WHY_SILENT)
        if dry_run:
            out.append(Row(session, state, why))
            continue
        try:
            with transaction.atomic():
                if done:
                    control.archive_session(session, by=REAPER, user=actor)
                session.reap_state, session.reaped_at = state, now
                Session.objects.filter(pk=session.pk).update(reap_state=state, reaped_at=now)
                _log(session, SessionOwnershipEvent.REAPED if done else SessionOwnershipEvent.NEEDS_JUDGMENT,
                     before=session.ownership, actor=actor, reason=why, system=SYS_REAPER)
            out.append(Row(session, state, why))
        except Exception:  # noqa: BLE001 — one row must not stop the sweep
            logger.exception("reaper could not settle %s", session.pk)
    return out


def counts(rows: list[Row], keys=(REAPED, NEEDS_JUDGMENT)) -> dict[str, int]:
    """How many rows took each action (`keys` always present)."""
    out: dict[str, int] = dict.fromkeys(keys, 0)
    for r in rows:
        out[r.action] = out.get(r.action, 0) + 1
    return out


# -- stale handoffs ------------------------------------------------------------

#: A turn this soon after a handoff is still its birth's (the work it was handed with).
HANDED_GRACE = timedelta(minutes=5)


def with_handed_at(rows):
    """Annotate `_handed`: when the session was last handed to its person."""
    E = SessionOwnershipEvent
    return rows.annotate(_handed=Subquery(
        E.objects.filter(session=OuterRef("pk"), kind__in=[E.CREATED, E.HAND_OFF, E.TAKE_OVER])
        .order_by("-at").values("at")[:1]))


def own_handoff_q() -> Q:
    """A handoff someone made to THEMSELVES when they started the session (a person's own
    `canopy agent dispatch --handoff`): nobody else asked them for anything, so nothing waits
    on them. Not one a board card made: its approver starts it, but an agent asked. Nor one
    handed over again since."""
    E = SessionOwnershipEvent
    log = E.objects.filter(session=OuterRef("pk"))
    return (Q(ownership=HANDOFF)
            & Exists(log.filter(kind=E.CREATED, actor=OuterRef("handoff_to")))
            & ~Exists(log.filter(kind__in=[E.HAND_OFF, E.TAKE_OVER]))
            & ~Exists(staleness.driving_turns().filter(raised_from_task__isnull=False)))


def stale_handoffs(rows, now=None):
    """Of `rows`: open handoffs (not a person's own branch or fork) handed more than
    `SESSION_HANDOFF_STALE` ago and untouched since: no turn on them after the handoff
    (past `HANDED_GRACE`), and idle the whole window."""
    now = now or timezone.now()
    cutoff = now - handoff_stale()
    touched = staleness.driving_turns().filter(created_at__gt=OuterRef("_handed") + HANDED_GRACE)
    return (transcript_read.with_activity(with_handed_at(
        rows.filter(ownership=HANDOFF).exclude(status=Session.ARCHIVED)
        .exclude(relation__in=list(BORN_REASON), created_by=F("handoff_to"))))
        .filter(_handed__lt=cutoff, _activity__lt=cutoff).exclude(Exists(touched)))


# -- lineage stats -----------------------------------------------------------

def stats(workspace_slugs: set[str], *, since) -> list[dict]:
    """Counts by owning agent, over `workspace_slugs`, for the improvement loop."""

    E = SessionOwnershipEvent
    rows: dict[str, dict] = {}

    def row(slug: str) -> dict:
        return rows.setdefault(slug or "", {
            "agent_slug": slug or "", "dispatched_managed": 0, "dispatched_handoff": 0,
            "closed_by_parent": 0, "orphaned": 0, "reaped": 0, "needs_judgment": 0,
            "handoffs_open_stale": 0, "take_overs": 0, "spawn_cap_refusals": 0,
            "ownership_refusals": 0, "settled": 0, "settle_handoffs": 0, "nudges": 0})

    events = E.objects.filter(workspace_id__in=workspace_slugs, at__gte=since)
    logins = dict(Agent.objects.filter(user__isnull=False).values_list("user_id", "slug"))
    for e in events.only("kind", "agent_slug", "to_ownership", "actor_id", "code", "system"):
        r = row(e.agent_slug)
        if e.kind == E.CREATED:
            r["dispatched_managed" if e.to_ownership == MANAGED else "dispatched_handoff"] += 1
        elif e.kind == E.CLOSED and e.agent_slug and logins.get(e.actor_id) == e.agent_slug:
            r["closed_by_parent"] += 1
        elif e.kind == E.REAPED:
            r["reaped"] += 1
        elif e.kind == E.SETTLED:
            r["settled"] += 1
        elif e.kind == E.HAND_OFF and e.system == SYS_SETTLE:
            r["settle_handoffs"] += 1
        elif e.kind == E.NUDGED:
            r["nudges"] += 1
        elif e.kind == E.TAKE_OVER:
            r["take_overs"] += 1
        elif e.kind == E.REFUSED:
            r["spawn_cap_refusals" if e.code == SPAWN_CAP else "ownership_refusals"] += 1
    live = Session.objects.filter(workspace_id__in=workspace_slugs)
    for slug in orphans(live).values_list("owner_agent__slug", flat=True):
        row(slug)["orphaned"] += 1
    for slug in (live.filter(reap_state=NEEDS_JUDGMENT).exclude(status=Session.ARCHIVED)
                 .values_list("owner_agent__slug", flat=True)):
        row(slug)["needs_judgment"] += 1
    for slug in stale_handoffs(live).values_list("owner_agent__slug", flat=True):
        row(slug)["handoffs_open_stale"] += 1
    return sorted(rows.values(), key=lambda r: r["agent_slug"])
