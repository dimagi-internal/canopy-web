"""Whose message may be delivered into a running DISPATCHED turn (`routing_orders.may_ride`).

A message delivered into a turn is acted on with that turn's login, credentials and mode. In a chat that is the
conversation's own turn, among the people let into it. A dispatched turn was given its authority by whoever
dispatched it, so a message joins it only when its sender gains nothing by that (`may_join`); any other waits
for the turn to end and runs as a turn of its own, as it did before delivery existed. Who may SEND is not decided
here: every send path has already asked `canopy_sessions.access`.

An agent that needs its message read before the turn ends marks it (`BEFORE_TURN_ENDS`). Such a message joins also a turn
canopy started (a schedule's), when both answer to the same person, or to nobody, and the sender runs the agent
(`_same_work`). The mark never adds anyone else, and a person's does nothing.
"""
from __future__ import annotations

from django.db.models import Q

from apps.canopy_sessions import access
from apps.workspaces import role_cap

from . import dispatch_approval
from . import initiator as who
from . import isolation, sensitivity, turn_asker, turn_mode
from .caller_context import acting_cap, is_verified
from .models import Turn

_CANOPYS_OWN = (who.USER, who.SYSTEM, who.AGENT)
#: `origin_ref` key: the sending agent needs the message read before the running turn ends (`SendIn.before_turn_ends`).
BEFORE_TURN_ENDS = "before_turn_ends"


def marked(turn: Turn) -> bool:
    """Whether an agent's own login sent `turn`'s message as needed before the running turn ends."""
    return ((turn.origin_ref or {}).get(BEFORE_TURN_ENDS) is True and turn.initiator_kind == who.USER
            and getattr(turn.initiator_user, "agent_identity", None) is not None)


def marked_q() -> Q:
    """`marked`, for a Turn queryset."""
    return Q(**{f"origin_ref__{BEFORE_TURN_ENDS}": True}, initiator_kind=who.USER, initiator_user__agent_identity__isnull=False)


def may_join(turn: Turn, holder: Turn) -> bool:
    """Whether queued `turn`, a message in the conversation dispatched turn `holder` runs in, may act with
    `holder`'s authority."""
    return _same_place(turn, holder) and not _private(turn, holder) and _no_wider(turn, holder)


def _same_place(turn: Turn, holder: Turn) -> bool:
    """The conversation is the turn's own agent's, in the turn's own workspace. A repo's session can be filed in
    another workspace (`filing.move`), whose people the turn does not work for."""
    session = turn.chat_session
    return (session is not None and not holder.job and session.agent_id == holder.agent_id
            and session.workspace_id == holder.tenant_slug)


def _private(turn: Turn, holder: Turn) -> bool:
    """A sensitive conversation, a learning run or a one-session review: each holds what one run alone may use."""
    session = turn.chat_session
    return (sensitivity.any_sensitive(turn, holder, session) or holder.initiator_via == "brain-run"
            or isolation.is_isolated(holder) or access.is_brain_conversation(session)
            or access.is_review_conversation(session))


def _no_wider(turn: Turn, holder: Turn) -> bool:
    """The turn answers to the message's sender, or to nobody, and gives them nothing their own turn would not:
    the very asker the turn was started by, or else someone who runs the agent."""
    if any(t.initiator_kind not in _CANOPYS_OWN or not is_verified(t) for t in (turn, holder)):
        return False
    if turn_asker.reads_for_of(turn) != turn_asker.reads_for_of(holder):
        return False
    if not _within_the_yes(turn, holder):
        return False
    cap = acting_cap(turn)      # applied to the sender, so `is_admin` below reads them in that role
    if cap and cap != role_cap.cap_from((holder.origin_ref or {}).get("acts_as")):
        return False
    if marked(turn) and _same_work(turn, holder):
        return True
    sender, answers_to = turn_asker.accountable_person(turn), turn_asker.accountable_person(holder)
    if answers_to is not None and answers_to != sender:
        return False
    if sender == answers_to and _asker(turn) == _asker(holder):
        return True
    # Another asker: a person's own words, or canopy's own turn for them. Never an agent that names them, nor
    # words an agent or canopy wrote in a turn of theirs (`written_by`).
    if who.written_by(turn) is not None:
        return False
    runs_it = turn.initiator_user_id is not None and sender is not None and sender.pk == turn.initiator_user_id
    return runs_it and holder.agent_id is not None and holder.agent.is_admin(sender)


def _same_work(turn: Turn, holder: Turn) -> bool:
    """A marked message (`marked`) whose sender runs `holder`'s agent, into work no person asked for, which answers to the
    same person as the sender's own work, or to nobody as it does. The message's own turn answers to them too, or its
    sender is the agent itself, whose work all along was theirs (`turn_asker.ON_ACCOUNT_OF`). A turn a person asked for may
    act as them, so it keeps its own rule; and none that runs unreviewed is joined when the message's own would not."""
    agent, sender = holder.agent, turn.initiator_user
    if agent is None or not (agent.is_own_login(sender) or agent.is_admin(sender)):
        return False
    if turn_asker.asking_person(holder) is not None:
        return False
    theirs, own = turn_asker.standing_of(holder, agent), turn_asker.standing_of(turn, agent)
    if theirs is None:
        return False
    if theirs.unattended:
        if own is None or not own.unattended:
            return False
    else:
        person, by = turn_asker.account_of(turn)
        if person != theirs.person_id:
            return False
        if own is None and not (agent.is_own_login(sender) and by == agent.pk):
            return False
        if own is not None and own.person_id != theirs.person_id:
            return False
    if holder.turn_mode != turn_mode.AUTO:
        return True
    mode = turn_mode.for_turn(turn, fresh=True)
    return mode is not None and mode.mode == turn_mode.AUTO


def _within_the_yes(turn: Turn, holder: Turn) -> bool:
    """A person's carried yes covers the one turn it was given for: only their own words add to that turn, and a
    message that brings a yes of its own keeps it for its own turn."""
    if dispatch_approval.of_turn(turn) is not None:
        return False
    given = dispatch_approval.of_turn(holder)
    return given is None or (turn.initiator_kind == who.USER and turn.initiator_user_id == given["user_id"]
                             and who.written_by(turn) is None)


def _asker(turn: Turn) -> tuple:
    return turn.initiator_kind, turn.initiator_user_id, turn.initiator_agent
