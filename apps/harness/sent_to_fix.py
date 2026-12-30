"""An agent dispatched to fix one record may open that record and mark it fixed.

Whoever dispatches the turn names the record (`TurnIn.fixes`), and must be able to manage it: the agent's own word, its
prompt and `origin_ref` count for nothing. The link is a row of its own (`SentToFix`), made with the turn. Two more
turns get one, each from canopy's own record:

* one canopy starts in the same conversation to go on with that work (`carry_on`): its wait for a pull request ended, or
  its run was cut off, by a move or a fault. Never one that a person's or another agent's message started.
* one the clock starts from a schedule that names the finding it checks (`ScheduleIn.checks`, `ScheduleCheck`),
  authorised as a dispatch is, when the schedule is made. An edit by someone who could not have sent it drops the link.
  Its result may also be that the fix did not hold (`to_check`), and each check records one.

What it opens, and only while the agent makes the request with its own login inside THAT turn (`assigned`): reading that
one record, and marking it fixed with the proof asked of any agent (or, for a check, open again with why). Not a list,
another record, or any other change to this one. Never a turn that is confined, sensitive, a contact's or a learning
run's, and never a stored, caller, act-as or OAuth token. The sender's own right is checked again at each use, so losing it ends this too. The agent must be a
member of the record's workspace, in the same organisation: this crosses no tenant.

Each kind of record says who may send for it (`register`): findings in `apps.brain.fixer`, investigations in
`investigation_fixer`.
"""
from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

from ninja.errors import HttpError

from apps.agents.models import Agent
from apps.canopy_sessions.models import BRAIN_RUN_METADATA_KEY
from apps.tokens import kinds
from apps.workspaces import services as wsvc

from . import acting_person, sensitivity, turn_asker
from . import initiator as who
from .models import AgentSchedule, ScheduleCheck, SentToFix, Turn
from .services import CONTINUES


@dataclass(frozen=True)
class Sender:
    """Who dispatches (`user`), who answers for it (`person`), the workspace of the record they may manage, and whether
    an agent sent to fix it could open it, where being a member there is not enough."""

    user: object
    person: object
    workspace: str
    could_open: Callable[[object], bool] = lambda agent: True


@dataclass(frozen=True)
class Assignment:
    """One record, the login that sent an agent to it, and the person who answers for that."""

    kind: str
    record_id: int
    sent_by: object
    answers_for: object
    to_check: bool = False

    def record(self, turn: Turn) -> SentToFix:
        return SentToFix.objects.create(turn=turn, kind=self.kind, record_id=self.record_id, sent_by=self.sent_by,
                                        answers_for=self.answers_for, to_check=self.to_check)

    def keep_on(self, schedule: AgentSchedule) -> None:
        """`schedule` checks this record from now on."""
        ScheduleCheck.objects.update_or_create(schedule=schedule, defaults={
            "kind": self.kind, "record_id": self.record_id, "sent_by": self.sent_by, "answers_for": self.answers_for})


#: kind -> `(request, record id)` to its `Sender`; raises (403 or 404) when the request may not manage the record.
_senders: dict[str, Callable[[object, int], Sender]] = {}


def register(kind: str, sender: Callable[[object, int], Sender]) -> None:
    _senders[kind] = sender


def check(request, payload, agent) -> Assignment | None:
    """The record this dispatch is sent to fix, or None when it names none. Raises when its sender may not manage the
    record, or the agent could not open it anyway."""
    if payload.fixes is None:
        return None
    if agent is None or payload.origin == Turn.ORIGIN_EMAIL:
        raise HttpError(422, "`fixes` goes with a turn dispatched to an agent (agent_slug), not a project or an email")
    return assign(request, payload.fixes.kind, payload.fixes.id, agent, name="fixes")


def assign(request, kind: str, record_id: int, agent, *, name: str) -> Assignment:
    """`request` sends `agent` to this record: the one rule for a dispatch and for a schedule. Raises as `check` does;
    `name` is the field that named the record."""
    sender = _senders[kind](request, record_id)
    if agent.user is None or not may_reach(agent, agent.user, sender.workspace):
        raise HttpError(422, f"{agent.slug} is not a member of {sender.workspace}, so it could not open {kind} "
                             f"{record_id}: add it there, or leave out `{name}` and close the {kind} yourself")
    if not sender.could_open(agent):
        raise HttpError(422, f"{agent.slug} does not read what {kind} {record_id} is about, so it could not open it: put "
                             f"it on that project, or leave out `{name}` and close the {kind} yourself")
    return Assignment(kind, record_id, sender.user, sender.person)


def of_schedule(schedule: AgentSchedule) -> Assignment | None:
    """What a turn the clock starts from `schedule` is sent to check, or None."""
    row = ScheduleCheck.objects.select_related("sent_by", "answers_for").filter(schedule=schedule).first()
    return Assignment(row.kind, row.record_id, row.sent_by, row.answers_for, to_check=True) if row is not None else None


def carry_on(was: Turn | None, turn: Turn) -> None:
    """`turn`, which canopy started in `was`'s conversation to go on with its work, is sent where `was` was. The caller
    knows both from canopy's own record (`enqueue_turn`'s `continues`, a wait's `turn`), never from a request."""
    row = SentToFix.objects.select_related("sent_by", "answers_for", "turn").filter(turn=was).first() if was else None
    if row is not None and turn_asker.turn_agent(was) == turn_asker.turn_agent(turn):
        link = Assignment(row.kind, row.record_id, row.sent_by, row.answers_for, to_check=row.to_check).record(turn)
        if row.to_check:                       # the same check: one result, judged from when it first started
            link.check_began_at, link.result_at = check_began(row), row.result_at
            link.save(update_fields=["check_began_at", "result_at"])


def check_began(link: SentToFix) -> dt.datetime:
    """When the check `link` is part of started, in this turn or in the one it goes on from."""
    turn = link.turn
    return link.check_began_at or turn.started_at or turn.claimed_at or turn.created_at


def sent_by_an_agent(turn: Turn) -> bool:
    """An agent's own login dispatched `turn` to a record it had the right to send to, and either a person answers for
    that or canopy saw that nobody asked for it: there is no one behind the turn whom canopy cannot vouch for."""
    if turn.initiator_kind != who.USER or turn.initiator_user_id is None:
        return False
    row = (SentToFix.objects.select_related("answers_for")
           .filter(turn=turn, sent_by_id=turn.initiator_user_id).first())
    return (row is not None and Agent.objects.filter(user_id=turn.initiator_user_id).exists()
            and (turn_asker.is_person(row.answers_for) or _unattended(turn)))


def _unattended(turn: Turn | None) -> bool:
    """canopy stamped `turn`, or the cut-off one it goes on from, as started by nobody. Both keys are `enqueue_turn`'s
    own: it drops a caller's copy."""
    seen = set()
    while turn is not None and turn.pk not in seen:
        seen.add(turn.pk)
        ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
        if ref.get(turn_asker.UNATTENDED_DISPATCH) is True:
            return True
        before = ref.get(CONTINUES)
        turn = Turn.objects.filter(pk=before).first() if before else None
    return False


def may_reach(agent, user, workspace: str) -> bool:
    """`user`, `agent`'s login, is a member of `workspace`, which is in the agent's own organisation."""
    roots = wsvc.tree_roots({agent.workspace_id, workspace})
    return roots[agent.workspace_id] == roots[workspace] and wsvc.is_member(user, workspace)


def own_turn(user) -> Turn | None:
    """The turn `user`, an agent's own login, makes this request inside, when it is one that may be sent to fix
    something or send another: not confined (`serving_turn`), sensitive, a contact's or a learning run's."""
    turn = turn_asker.serving_turn(user, session_login_live=True)
    if turn is None or turn.initiator_kind == who.CONTACT or turn.initiator_contact_id:
        return None
    conversation = turn.chat_session
    if sensitivity.is_sensitive(turn) or sensitivity.is_sensitive(conversation):
        return None
    if turn.initiator_via == "brain-run" or BRAIN_RUN_METADATA_KEY in (getattr(conversation, "metadata", None) or {}):
        return None
    return turn


def sender_turn(request) -> tuple[bool, Turn | None]:
    """Whether `request` comes from someone who may send at all: a person as themselves, or an agent's own login inside
    its turn (then that turn too)."""
    turn = own_turn(request.user)
    if turn is not None:
        return True, turn
    kind = kinds.of_request(request)
    person = (not getattr(request, "via_mcp", False) and kind is not None and kind.name in (kinds.SESSION, kinds.PAT)
              and acting_person.refusal(request) is None)
    return person, None


def assigned(request, kind: str, record_id: int, workspace: str) -> SentToFix | None:
    """The dispatch that sent the turn behind `request` to fix this record of `workspace`, or None. The caller still
    asks whether its sender may manage the record now."""
    turn = own_turn(getattr(request, "user", None))
    if turn is None or workspace not in wsvc.request_member_slugs(request):
        return None
    row = (SentToFix.objects.select_related("sent_by", "answers_for")
           .filter(turn=turn, kind=kind, record_id=record_id, sent_by__is_active=True).first())
    if row is None or not may_reach(turn_asker.turn_agent(turn), request.user, workspace):
        return None
    return row
