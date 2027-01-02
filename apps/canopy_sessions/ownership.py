"""Who drives a session to done: the rule at birth, and the one writer after it.

`Session.ownership` is one of (`harness/session_ownership.py`):

* **managed** — an agent started it for its own work: that agent (`Session.owner_agent`)
  drives it to done, and when it finishes it REPORTS BACK to its parent
  (`lineage_api.report_back`; a close-out that did not is relayed, `lineage_api.relay_closeout`).
  It may outlive the turn that started it. Its owner is an editor of it
  (`access._managed_child_q`), so it can drive it, read its outcome and close it.
* **handoff** — made for a named person (`handoff_to`) to take over, with a one-line
  `handoff_reason`. It is on that person's attention list until closed
  (`canopy_sessions.attention`); the parent's duty ends at the handoff.
* **own** — work canopy itself started (a schedule, a trigger, an investigation, an approved
  card that named nobody). The agent running it owns it. It may say what it came from
  (`parent_*`), but answers to no parent: the turn-end settle closes it (`housekeeping`).
* **""** — a person's own conversation or work, or a row older than the rule. A person's own
  branch or fork is born `handoff` to them (`born_of_person`).

**An agent never gets a default.** `for_create` is the one check every route by which a caller
starts an agent's work asks before anything is written: when an agent is behind the create
(`creating_agent`: its own login, or a token it acts as a person with) and it named no mode, or
a handoff with no reason, it is refused `ownership_required`; past a spawn cap, `spawn_cap`. A
person may leave it out. Canopy's own code says `own(agent)`; `tests/test_turns_say_who_owns_them.py`
fails on an enqueue that says nothing.

A turn carries its declaration to the session its runner makes for it (`adopt_from_turn`,
from `harness.session_sync`). After birth `transition` (take over, hand off, hand back) and
the settle's `hand_to` are the only writers, and every change is a `SessionOwnershipEvent`
(who, from, to, why, when).

Beside it: `judging.py` (is a session clearly done?), `reaper.py` (orphans and stale
handoffs), `housekeeping.py` (the sweeps, their switches, who may run them),
`ownership_stats.py` (the counts).
"""
from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.agents.models import Agent
from apps.api.errors import TYPE_VALIDATION, ProblemError
from apps.common import request_context
from apps.harness import provenance, turn_asker
from apps.harness.models import Turn
from apps.harness.session_ownership import ASKABLE, HANDOFF, MANAGED, NONE, OWN, Declared, own
from apps.harness.turn_agent_tokens import turn_agent as acting
from apps.tokens import kinds
from apps.workspaces import services as wsvc

from . import lineage, reopened
from .models import Session, SessionOwnershipEvent, SessionParticipant

logger = logging.getLogger(__name__)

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
FIX = ("`ownership: managed`, or `ownership: handoff` with a `handoff_reason` (`canopy agent dispatch "
       "--managed`, or `--handoff --handoff-reason ...`)")
REASON_MAX = 300
#: Why a person's own branch or fork is handed to them at birth.
BORN_REASON = {lineage.BRANCH: "you branched this", lineage.FORK: "you forked this"}
TAKE_OVER_REASON = "taken over"
#: The actor name the reaper's events carry.
REAPER = "canopy"
#: Canopy's own sweeps, as an event's `system` (served `system:<name>`).
SYS_REAPER, SYS_SETTLE, SYS_NUDGE = "reaper", "settle", "nudge"
#: A schedule's new run closed an earlier one (`schedule_takeover`): one it goes on from, or one that was over.
SYS_TAKEOVER, SYS_NEXT_RUN = "takeover", "next_run"


class OwnershipRefused(ProblemError):
    """A create or a transition the ownership rule refuses: 422 with a stable `error` code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(422, "Session ownership refused", type_=TYPE_VALIDATION, detail=detail,
                         members={"error": code})
        self.code = code


# -- settings ----------------------------------------------------------------

def managed_cap() -> int:
    return int(getattr(settings, "SESSION_SPAWN_CAP_MANAGED_PER_TURN", 8))


def depth_cap() -> int:
    return int(getattr(settings, "SESSION_SPAWN_CAP_DEPTH", 3))


# -- small readers -----------------------------------------------------------

def one_line(text) -> str:
    """A reason as stored: one line, whitespace collapsed, at most `REASON_MAX`."""
    return " ".join(str(text or "").split())[:REASON_MAX]


def agent_of_login(user):
    """The agent whose own login `user` is, or None for a person."""
    if user is None or not getattr(user, "is_authenticated", False):
        return None

    return Agent.objects.filter(user_id=user.pk).first()


def creating_agent(user):
    """The agent whose act this create is, or None for a person's: its own login, or a token
    a turn speaks for a person with (its conversation's caller token, or an act-as-you
    permission), which signs in as that person. Read from the credential, never a claim.

    None too for a site's visitor, even one that signs in as an agent (a host that starts its
    agent's run in its chat panel): the panel opens a conversation, and has no way to say."""
    kind = kinds.kind_of(request_context.current().get("credential"))
    if kind is not None and kind.name == kinds.DELEGATED:
        return None
    agent = agent_of_login(user)
    if agent is not None:
        return agent
    if kind is None or not kind.speaks_for_a_turn:
        return None
    return turn_agent(provenance.resolve_turn(provenance.token_turn()))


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
    """Managed children of `parent_turn` still open: its sessions not archived (nor somebody
    else's since they were closed, `reopened`), and its dispatched turns not yet ended and with no session yet."""

    sessions = Session.objects.filter(~reopened.by_others_q(), parent_turn=parent_turn, ownership=MANAGED).exclude(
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


def _refuse_undeclared(asked: dict, say: dict) -> None:
    """What a declaration must hold: a mode, and for a handoff why."""
    mode = asked.get("ownership") or ""
    if not mode:
        _refuse(OWNERSHIP_REQUIRED, "An agent says who owns each session it starts: managed (an agent "
                "drives it to done and it reports back here) or handoff (a named person takes it "
                f"over, and why). There is no default. Pass {FIX}.", **say)
    if mode not in ASKABLE:
        raise OwnershipRefused(OWNERSHIP_REQUIRED, f"ownership is `managed` or `handoff`: {FIX}")
    if mode == HANDOFF and not one_line(asked.get("handoff_reason")):
        _refuse(OWNERSHIP_REQUIRED, "A handoff says in one line why that person takes it over "
                f"(handoff_reason). Pass {FIX}.", **say)


def _refuse_past_a_cap(mode: str, *, parent_turn, parent_session, say: dict) -> None:
    if parent_session is not None and depth_of(parent_session) + 1 > depth_cap():
        _refuse(SPAWN_CAP, f"This child would be more than {depth_cap()} sessions deep "
                "(SESSION_SPAWN_CAP_DEPTH): finish the work here, or hand it to a person.", **say)
    if mode == MANAGED and parent_turn is not None and open_managed_children(parent_turn) >= managed_cap():
        _refuse(SPAWN_CAP, f"This turn already has {managed_cap()} open managed children "
                "(SESSION_SPAWN_CAP_MANAGED_PER_TURN): let one finish and report back, close one, "
                "or hand one off first.", **say)


def for_create(user, *, parent, asked: dict, workspace_slug: str, unsaid: Declared = NONE) -> Declared:
    """THE check before a caller starts a session (or the turn that will make one).

    `parent` is the create's `parent` (payload or internal), resolved with the request's
    headers exactly as the creation will resolve it (`provenance.parent_fields`); `asked`
    is `requested(payload)`. Returns what the session is born with, or raises
    `OwnershipRefused`. An agent (`creating_agent`) must say, and meets the spawn caps; a
    person who says nothing gets `unsaid`: their own conversation, unless the route starts
    work that is the agent's (`own`)."""
    creator = creating_agent(user)
    if creator is None and not asked.get("ownership"):
        return unsaid
    say = {"user": user, "workspace_slug": workspace_slug, "agent": creator}
    _refuse_undeclared(asked, say)
    mode = asked["ownership"]
    fields, _record = provenance.parent_fields(parent, strict=True)
    parent_turn, parent_session = fields.get("parent_turn"), fields.get("parent_session")
    if parent_session is None and parent_turn is not None and parent_turn.canopy_session_id:
        parent_session = parent_turn.canopy_session
    if creator is not None:
        _refuse_past_a_cap(mode, parent_turn=parent_turn, parent_session=parent_session, say=say)
    # The parent turn's agent; an agent creating with no turn named owns it itself.
    owner = turn_agent(parent_turn) or creator
    if mode == MANAGED:
        if owner is None and (parent_turn is not None or parent_session is not None):
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "`managed` is for a child an agent drives, and the parent "
                                   "you named is a chat with no agent. Leave `ownership` out: the session is then "
                                   "yours, linked to this chat, and yours to close (close_session). Or hand it "
                                   "to a person: ownership=handoff with handoff_reason.")
        if owner is None:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "`managed` is for a child an agent's turn drives: "
                                   f"name that turn as `parent`, or hand it to a person. Pass {FIX}.")
        return Declared(MANAGED, owner_agent=owner)
    target = asked.get("handoff_to")
    person = _person(target, workspace_slug) if target not in (None, "") else _default_person(parent_turn, user)
    if person is None:
        raise OwnershipRefused(OWNERSHIP_REQUIRED, "No person could be worked out for this handoff from "
                               "its parent turn: name them with handoff_to (an email).")
    return Declared(HANDOFF, person, one_line(asked.get("handoff_reason")), owner)


def check_spec(spec: dict, *, user, workspace_slug: str) -> None:
    """A deferred turn filed on a card (`on_approve[]`, `harness.dispatch`) says who owns the
    session it will make, as a dispatch does: refused here, when the card is filed. A person
    may leave it out."""
    creator = creating_agent(user)
    if creator is None and not spec.get("ownership"):
        return
    _refuse_undeclared(spec, {"user": user, "workspace_slug": workspace_slug, "agent": creator})
    if spec["ownership"] == HANDOFF and spec.get("handoff_to") not in (None, ""):
        _person(spec["handoff_to"], workspace_slug)


def for_spec(spec, *, target, parent_turn, sender_agent, approver, workspace_slug: str) -> Declared:
    """What the session an approved card's turn makes is born with: the spec's own
    declaration (`check_spec` held it when it was filed). A managed child is its parent
    turn's agent's (else the card's agent's); a handoff names its person, else the
    person who approved the card, else the person the parent turn works for. One that
    declares nothing, or whose handoff has nobody left to go to, is `target`'s own work."""
    mode = getattr(spec, "ownership", "") or ""
    if mode == MANAGED:
        return Declared(MANAGED, owner_agent=turn_agent(parent_turn) or sender_agent)
    if mode != HANDOFF:
        return own(target)
    named = getattr(spec, "handoff_to", None)
    person = None
    if named not in (None, ""):
        try:
            person = _person(named, workspace_slug)
        except OwnershipRefused:
            person = None
    if person is None and approver is not None and agent_of_login(approver) is None:
        person = approver
    if person is None:
        person = _default_person(parent_turn, None)
    if person is None:
        return own(target)
    return Declared(HANDOFF, person, one_line(getattr(spec, "handoff_reason", "")) or "handed to you",
                    turn_agent(parent_turn) or sender_agent)


def born_of_person(relation: str, created_by) -> Declared:
    """A person's own branch or fork of a session is handed to them at birth."""
    if relation in BORN_REASON and created_by is not None and agent_of_login(created_by) is None:
        return Declared(HANDOFF, created_by, BORN_REASON[relation], None)
    return NONE


def join(session: Session, person) -> None:
    """The person a session is handed to can work in it (an editor row, never a demotion)."""
    if person is None:
        return
    row, made = SessionParticipant.objects.get_or_create(
        session=session, user=person, defaults={"role": SessionParticipant.EDITOR})
    if not made and row.role == SessionParticipant.VIEWER:
        row.role = SessionParticipant.EDITOR
        row.save(update_fields=["role"])


def log_event(session: Session, kind: str, *, before: str, actor=None, reason: str = "",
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
    if not declared:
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
        join(session, session.handoff_to)
    log_event(session, SessionOwnershipEvent.CREATED, before="", actor=actor, reason=session.handoff_reason)


def managing_agent(turn):
    """The agent that dispatched `turn`: the parent turn's, else the login that sent it with no turn named."""
    return turn_agent(turn.parent_turn if turn.parent_turn_id else None) or agent_of_login(turn.enqueued_by)


def _owner_from_turn(session: Session, turn):
    """The agent that owns the session `turn`'s runner made: for `own` work the agent running
    it, else the one that dispatched it."""
    if turn.ownership == OWN:
        return session.agent if session.agent_id else turn_agent(turn)
    return managing_agent(turn)


def adopt_from_turn(session: Session, turn) -> bool:
    """The session a runner made for `turn` takes the ownership the turn was enqueued
    with, when it has none yet. Returns whether anything changed."""
    if session is None or turn is None or not turn.ownership or session.ownership:
        return False
    parent = turn.parent_turn if turn.parent_turn_id else None
    stamp(session, Declared(turn.ownership, turn.handoff_to, turn.handoff_reason,
                            _owner_from_turn(session, turn)))
    if not session.parent_turn_id and parent is not None:
        session.parent_turn = parent
    session.save(update_fields=["ownership", "handoff_to", "handoff_reason", "owner_agent",
                                "parent_turn", "updated_at"])
    born(session, actor=turn.enqueued_by or turn.initiator_user)
    return True


def made_for(session: Session, turn) -> bool:
    """Whether `session`, recorded before its turn was linked to it, was made for `turn`:
    both came from the same parent turn, or neither has a parent, nobody opened the session
    and `turn` is the first in it. Never a session some other conversation started."""
    if session.parent_turn_id != turn.parent_turn_id:
        return False
    if turn.parent_turn_id:
        return True
    if session.created_by_id or session.contact_id or session.parent_session_id:
        return False
    return not Turn.objects.filter(Q(canopy_session=session) | Q(chat_session=session)).exclude(pk=turn.pk).exists()


# -- after birth -------------------------------------------------------------

def transition(session: Session, *, user, to: str, handoff_to=None, reason: str = "") -> str:
    """Take over, hand off or hand back — the one writer of a session's ownership after
    birth. Returns the event kind it logged ("" for a no-op). The caller has write in
    `session` (`access.can_write`), except a hand back, which is the handoff person's.

    * take over — `handoff` to yourself, from a `managed` child;
    * hand off — `handoff` to a named person (default: the person the parent turn works
      for) with a reason;
    * hand back — `managed`, by the person it was handed to, to its owner agent: a managed
      child again, or that agent's own work again (`own`) if that is what it was."""
    if session.status == Session.ARCHIVED:
        raise OwnershipRefused(OWNERSHIP_REQUIRED, "this session is closed; its ownership no longer changes")
    before = session.ownership
    reason = one_line(reason)
    if to == MANAGED:
        if session.owner_agent_id is None:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "no agent owned this session before, so there is "
                                   "nobody to hand it back to")
        if before == MANAGED:
            return ""
        if session.handoff_to_id != user.pk:
            raise OwnershipRefused(OWNERSHIP_REQUIRED, "only the person it was handed to can hand it back")
        session.ownership, session.handoff_to, session.handoff_reason = _before_handoff(session), None, ""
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
            join(session, session.handoff_to)
        log_event(session, kind, before=before, actor=user, reason=reason)
    return kind


def _before_handoff(session: Session) -> str:
    """What a handed-over session goes back to being. Only a managed child reports to a
    parent, so a session that never was one (canopy's own work, settled onto a person)
    goes back to `own`."""
    E = SessionOwnershipEvent
    last = (session.ownership_events.filter(kind__in=(E.HAND_OFF, E.TAKE_OVER), to_ownership=HANDOFF)
            .exclude(from_ownership=HANDOFF).order_by("-at", "-pk").first())
    return MANAGED if last is None or last.from_ownership == MANAGED else OWN


def hand_to(session: Session, person, *, reason: str, system: str, actor=None) -> None:
    """A sweep hands a session nobody attended to `person`, who can then work in it. Its
    agent stays its owner, so they can hand it back."""
    before = session.ownership
    session.ownership, session.handoff_to, session.handoff_reason = HANDOFF, person, reason
    if session.agent_id and not session.owner_agent_id:
        session.owner_agent = session.agent
    session.reap_state, session.reaped_at = "", timezone.now()
    with transaction.atomic():
        session.save(update_fields=["ownership", "handoff_to", "handoff_reason", "owner_agent",
                                    "reap_state", "reaped_at", "updated_at"])
        join(session, person)
        log_event(session, SessionOwnershipEvent.HAND_OFF, before=before, actor=actor, reason=reason, system=system)


def note_closed(session: Session, user) -> None:
    """A child was closed or archived by someone: the log says who (lineage-stats tells
    a close by the parent's own agent from anyone else's). Never raises."""
    if not session.ownership:
        return
    try:
        log_event(session, SessionOwnershipEvent.CLOSED, before=session.ownership, actor=user)
    except Exception:  # noqa: BLE001
        logger.exception("could not log the close of %s", session.pk)


def note_closed_again(session: Session, user) -> None:
    """Somebody closed or archived a managed child that was archived already. Its machine may have reported the task gone,
    which logs no close, so theirs is logged, once: what comes after it is not its parent's (`reopened.py`)."""
    if session.ownership == MANAGED and not reopened.close_stands(session):
        note_closed(session, user)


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
