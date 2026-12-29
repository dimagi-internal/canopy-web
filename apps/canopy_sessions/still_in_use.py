"""An agent may not end a session somebody is using without saying so.

An agent told to "close the old sessions" picks them from a list, and a list does not say which one a person is
in the middle of. So when an agent (its own login, or a token a turn holds) archives or closes a session that is
working right now, has a message waiting, or that a person or contact wrote in within `RECENT`, it is refused with what to pass if it is meant
(`even_if_in_use`). A managed child is its owner agent's to close at any time, and so is the session the agent is
speaking from. People are never refused, and canopy's own sweeps have their own rules (`judging`, `reaper`).
"""
from __future__ import annotations

import datetime as dt

from django.db.models import Q
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import provenance
from apps.harness.models import Turn

from . import ownership, person_wrote, placement, staleness, transcript_read
from .models import Message, Session

#: How long after a person wrote in a session it still counts as theirs.
RECENT = dt.timedelta(hours=6)
#: `close_session`'s stable reason for it.
IN_USE = "in_use"


def spoken_from(session: Session) -> bool:
    """Whether the request comes from inside `session` itself."""
    parent = provenance.requested_parent()
    if str(parent.get("session") or "") == str(session.pk):
        return True
    turn = provenance.resolve_turn(parent.get("turn"))
    return turn is not None and session.pk in (turn.chat_session_id, turn.canopy_session_id)


def asked_by_its_own_turn(user, session: Session) -> bool:
    """Whether the agent of `session` is asking, or its running turn: the ones who cannot wait for that turn to
    end before they ask."""
    agent = ownership.creating_agent(user)
    return (agent is not None and session.agent_id == agent.pk) or spoken_from(session)


def _person_wrote_since(session: Session, since) -> bool:
    turns = staleness.driving_turns_of(session)
    somebody = staleness.person_turn_q() | Q(initiator_kind=who.CONTACT)
    if turns.filter(somebody, created_at__gte=since).exists():
        return True
    # Typed straight into the terminal: no turn records it, and a turn's own prompt is no such line.
    # An old line can arrive now (a laptop back online, a history shipped late), so its own time decides.
    typed = [m for m in session.messages.filter(role=Message.USER, typed=True, created_at__gte=since)
             .only("plaintext", "content", "created_at") if person_wrote.written_at(m) >= since]
    binding = getattr(session, "runner_binding", None)
    if (binding is not None and binding.last_interacted_at is not None and binding.last_interacted_at < since
            and binding.reported_at is not None):
        # Its box has reported since the line came in, and says nothing happened there lately.
        typed = [m for m in typed if m.created_at >= binding.reported_at]
    if not typed:
        return False
    asked = {transcript_read._normalized_prompt(p) for p in turns.values_list("prompt", flat=True)}
    return any(transcript_read._normalized_prompt(m.plaintext) not in asked for m in typed)


def refusal(user, session: Session, *, verb: str) -> str:
    """Why `user` may not `verb` (archive, close) `session` yet, or "" when they may."""
    if session.status == Session.ARCHIVED:
        return ""
    agent = ownership.creating_agent(user)
    if agent is None:
        return ""
    if session.ownership == ownership.MANAGED and session.owner_agent_id == agent.pk:
        return ""
    if placement.busy_reason(session):
        why = "it is working right now"
    elif Turn.objects.filter(staleness.person_turn_q() | Q(initiator_kind=who.CONTACT), chat_session=session,
                             status=Turn.QUEUED).exists():
        why = "a message somebody wrote in it still waits for its answer"
    elif _person_wrote_since(session, timezone.now() - RECENT):
        why = f"a person wrote in it in the last {RECENT.seconds // 3600} hours"
    else:
        return ""
    if spoken_from(session):
        return ""
    return (f"This session is in use: {why}. Leave it out of a clean-up. If its person asked for exactly this "
            f"session to end, {verb} it again with even_if_in_use=true.")
