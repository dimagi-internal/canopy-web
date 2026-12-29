"""An agent dispatched to fix one record may open that record and mark it fixed.

Whoever dispatches the turn names the record (`TurnIn.fixes`), and must be able to manage it: the agent's own word, its
prompt and `origin_ref` count for nothing. The link is a row of its own (`SentToFix`), made with the turn.

What it opens, and only while the agent makes the request with its own login inside THAT turn (`assigned`): reading that
one record, and marking it fixed with the proof asked of any agent. Not a list, another record, or any other change to
this one. Never a turn that is confined, sensitive, a contact's or a learning run's, and never a stored, caller, act-as
or OAuth token. The sender's own right is checked again at each use, so losing it ends this too. The agent must be a
member of the record's workspace, in the same organisation: this crosses no tenant.

Each kind of record says who may send for it (`register`): findings in `apps.brain.fixer`, investigations in
`investigation_fixer`.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ninja.errors import HttpError

from apps.canopy_sessions.models import BRAIN_RUN_METADATA_KEY
from apps.tokens import kinds
from apps.workspaces import services as wsvc

from . import acting_person, sensitivity, turn_asker
from . import initiator as who
from .models import SentToFix, Turn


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
    kind: str
    record_id: int
    sender: Sender

    def record(self, turn: Turn) -> SentToFix:
        return SentToFix.objects.create(turn=turn, kind=self.kind, record_id=self.record_id,
                                        sent_by=self.sender.user, answers_for=self.sender.person)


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
    kind, record_id = payload.fixes.kind, payload.fixes.id
    sender = _senders[kind](request, record_id)
    if agent.user is None or not may_reach(agent, agent.user, sender.workspace):
        raise HttpError(422, f"{agent.slug} is not a member of {sender.workspace}, so it could not open {kind} "
                             f"{record_id}: add it there, or dispatch without `fixes` and close the {kind} yourself")
    if not sender.could_open(agent):
        raise HttpError(422, f"{agent.slug} does not read what {kind} {record_id} is about, so it could not open it: put "
                             f"it on that project, or dispatch without `fixes` and close the {kind} yourself")
    return Assignment(kind, record_id, sender)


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
