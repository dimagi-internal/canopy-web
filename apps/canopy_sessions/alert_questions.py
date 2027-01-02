"""What the alert framework asks of a conversation that put an alert's question to a person (`alerts.open_question`).

The framework imports no product app, so it reaches these by dotted path.
"""
from __future__ import annotations

from apps.harness import sensitivity, turn_asker
from apps.harness.models import Turn

from . import access, close_policy
from .models import Session


def state(session: Session, since) -> str:
    """Of a question asked in `session` at `since`: `answered` (a person has written there since), `closed` (nobody
    answered and the conversation is closed or its words deleted), or `open`."""
    if close_policy.person_wrote_since(session, since):
        return "answered"
    closed = session.status == Session.ARCHIVED or access.is_content_deleted(session)
    return "closed" if closed else "open"


def reads(request, session: Session) -> bool:
    """Would this request be served `session` itself? The same rule, a token's own workspace limits included."""
    from .api import readable_sessions  # noqa: PLC0415 — `lineage_api`, which that module's router loads, asks this app

    return readable_sessions(request).filter(pk=session.pk).exists()


def storable(session: Session | None, words: str) -> str:
    """`words` as an alert may keep them: none of a sensitive conversation's, which canopy-web cannot hold in clear."""
    return "" if sensitivity.is_sensitive(session) else words


def asking_session(request) -> Session | None:
    """The conversation an agent's request is made in, from the login canopy-web issued for its turn. None for any
    other login, and while canopy does not know the turn's session yet."""
    turn = turn_asker.serving_turn(request.user, credential=getattr(request, "auth_credential", None),
                                   session_login_live=True)
    if turn is None:
        return None
    if turn.origin == Turn.ORIGIN_EMAIL and not turn.canopy_session_id:
        return None  # so far only its thread's anchor, which nobody reads
    return turn.home_session
