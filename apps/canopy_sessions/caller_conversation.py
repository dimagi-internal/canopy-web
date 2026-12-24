"""A caller's conversation: one whose runner session is confined to what that caller may do.

A caller's turn runs in its own confined session, and the conversation it belongs to is
bound to that session (`RunnerBinding`). A message there from someone whose turn would run
as the WHOLE agent has nowhere right to go: in the confined session it can do only what the
caller may, and in a full one the conversation's other people would read work done with the
agent's whole access. So canopy's chat send paths refuse it (`refuse`, asked by
`send_paths.send_from`; the same block is the composer's preview,
`apps.agents.session_context`) and name the way on: `continue_as_yourself.start`, a session
of that person's own with this conversation quoted in its first message.

Slack and email are not refused here: mail runs on its own thread key per profile, and
Slack answers that person in a thread of their own (`slack.services._fork_from_caller`).
"""
from __future__ import annotations

from django.db.models import Q

from apps.agents import refusals, turn_context
from apps.api.errors import TYPE_CONFLICT, ProblemError
from apps.harness.models import Turn

#: How the laptop runner names an emdash task it opened (`canopy_runner.session_naming`):
#: confined, which `profile_guard` recognises by exactly this, and full.
CONFINED_TASK, FULL_TASK = "cx-", "c-"


def _turns_of(session):
    return Turn.objects.filter(Q(chat_session=session) | Q(canopy_session=session))


def is_confined(session) -> bool:
    """Whether the runner session `session` is bound to is a caller's confined one.

    Two recorded facts say so: the task name the runner gave it, and the profile in the
    thread key it was recorded under (`<thread>#<profile>`; a cloud runner's session has no
    task name). A key is only text, and a dispatcher may put a `#` in its own, so the
    second counts only when a turn of this conversation ran in that profile."""
    binding = getattr(session, "runner_binding", None)
    if binding is None:
        return False
    if binding.session_key.startswith(CONFINED_TASK):
        return True
    if binding.session_key.startswith(FULL_TASK):
        return False
    _, marked, profile = (binding.thread_key or "").rpartition("#")
    return bool(marked and profile) and _turns_of(session).filter(capability=profile).exists()


def caller_name(session) -> str:
    """Who the confined conversation is with: the asker of its latest confined turn, as the
    conversation's readers already see them named. "" when nobody is."""
    turn = (_turns_of(session).exclude(capability="").select_related("initiator_user", "initiator_contact")
            .order_by("-created_at").first())
    if turn is None:
        return ""
    if turn.initiator_user_id:
        return turn.initiator_user.get_full_name().strip() or turn.initiator_user.email
    contact = turn.initiator_contact
    return (contact.display_name or contact.email or "").strip() if contact is not None else ""


def refusal(session) -> refusals.Refusal:
    return refusals.make(refusals.Code.CALLER_CONVERSATION, agent=session.agent, session=session,
                         caller=caller_name(session))


class CallerConversation(ProblemError):
    """A send into a caller's conversation from someone whose turn would run as the whole
    agent: 409, `error: caller_conversation`, and the refusal's own words."""

    def __init__(self, refused: refusals.Refusal):
        super().__init__(409, "This is someone else's conversation", type_=TYPE_CONFLICT,
                         detail=refused.message,
                         members={"error": refused.code, "why": refused.why, "how_to_fix": refused.how_to_fix,
                                  "who_can_fix": refused.who_can_fix})
        self.code = refused.code


def refuse(session, *, initiator, requested: str | None = None) -> None:
    """Raise `CallerConversation` when this send would be a whole-agent turn in a caller's
    conversation. The question is the one the enqueue is about to ask, of the same turn."""
    if session.agent_id is None or initiator is None or not is_confined(session):
        return
    turn = Turn(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, **initiator.fields())
    if turn_context.for_turn(turn, session.agent, requested).access == turn_context.FULL:
        raise CallerConversation(refusal(session))
