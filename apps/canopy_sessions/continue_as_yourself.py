"""Carrying a caller's conversation on as yourself: a session of your own, with it quoted.

The way on from `caller_conversation`'s refusal. The caller's conversation is confined to
what they may do and is read by its own people, so someone whose turn runs as the whole
agent does not work in it: they get a new session with the same agent, theirs alone, whose
first message holds the earlier conversation as reference (`lineage.quoted_prompt`) and
then their own words.

The source keeps its state, and its hand-off when it was handed to this person: only
closing it settles that (`attention`), and its caller has not been answered by this.
"""
from __future__ import annotations

from django.db import transaction

from apps.agents import turn_context
from apps.api.errors import ProblemError
from apps.harness import runner_requirements as rr
from apps.harness import sensitivity
from apps.harness.models import Turn

from . import access, caller_conversation, lineage, ownership, send_paths, services
from .models import Session

def _refuse(status: int, code: str, detail: str):
    raise ProblemError(status, "This conversation can't be continued as yourself", detail=detail,
                       members={"error": code})


def start(source: Session, user, *, text: str = "", initiator, chat_surface: bool, runner_requirements=(),
          client_id: str = "") -> Session:
    """`user`'s own session with `source`'s agent, started with `text` and `source` quoted.

    A `lineage.BRANCH`: it records where it came from and takes none of `source`'s people,
    its channel or its runner pin. `source` is left as it is, for its caller. The caller has
    checked that `user` may read `source`."""
    agent = source.agent
    if sensitivity.is_sensitive(source):
        _refuse(403, "sensitive", sensitivity.REFUSAL)
    if access.is_review_conversation(source) or access.is_brain_conversation(source):
        _refuse(409, "not_continuable", "This conversation only reads what it was asked to review, so it is not "
                "carried on anywhere else.")
    if access.is_content_deleted(source):
        _refuse(409, "content_deleted", access.CONTENT_DELETED_REFUSAL)
    if agent is None or not caller_conversation.is_confined(source):
        _refuse(409, "not_a_callers_conversation", "This is not a caller's conversation: write in it, or fork it.")
    if ownership.agent_of_login(user) is not None:
        _refuse(403, "not_a_person", "Only a person continues a conversation as themselves. An agent starts a "
                "session of its own with POST /api/canopy-sessions/ and `parent`.")
    # Asked with no conversation in hand, because that is what it starts: one of their own.
    standing = turn_context.for_turn(Turn(origin=Turn.ORIGIN_CANOPY_WEB_CHAT, agent=agent, **initiator.fields()), agent)
    if standing.refused:
        _refuse(403, standing.refusal.code, standing.refusal.message)
    if standing.access != turn_context.FULL:
        _refuse(403, "not_whole_agent", f"Your own place on {agent.slug}'s access list does not open the whole "
                f"agent, so there is nothing more to continue with: start a conversation with {agent.slug} instead.")
    who = caller_conversation.caller_name(source)
    # All or nothing: a first message that is refused leaves no empty session behind.
    with transaction.atomic():
        child = services.create_session(
            workspace=source.workspace, created_by=user, agent=agent, title=source.title,
            relation=lineage.BRANCH, parent={"session": source})
        binding = getattr(source, "runner_binding", None)
        if getattr(binding, "transcript_id", ""):
            child.parent_claude_session = binding.transcript_id[:100]
            child.save(update_fields=["parent_claude_session", "updated_at"])
        # It carries the source's words on, so it is held to what the source requires.
        services.add_runner_requirements(child, rr.requirements_of_session(source))
        _message, turn = send_paths.send_from(
            "rest", session=child, text=lineage.quoted_prompt(source, text.strip(), caller=who), user=user,
            client_id=client_id, runner_requirements=runner_requirements, chat_surface=chat_surface, initiator=initiator)
        if turn is not None and turn_context.was_refused(turn):
            _refuse(403, "refused", turn.result_note)
    return child
