"""An agent's chat leaves an automatic note in the same agent's other chat (`own_chat_notes.py`). Mounted at
`/api/canopy-sessions/...` before the `/{session_id}` routes (`apps/api/api.py`)."""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate

from . import own_chat_notes
from .api import _session_or_404
from .schemas import OwnChatNoteIn, OwnChatNoteKeptOut, OwnChatNoteOut

router = Router(auth=session_auth, tags=["chat"])

KEPT = ("Kept. That chat's agent is given it, marked as automatic, when it next works or reads who_is_asking; it does "
        "not start it, and no answer comes back by itself.")


@router.post("/own-chat-notes", response=OwnChatNoteKeptOut,
             summary="Leave an automatic note in another of your own chats with the same person")
@gate("agent-login", kind="conversation")
def leave_note_in_own_chat(request: HttpRequest, payload: OwnChatNoteIn):
    """Tell another chat of yours something it needs: a shared server is free, the person decided something here. For
    an agent, from inside its running turn, with the login canopy gave that turn (403 otherwise).

    The other chat must be yours, open, in the same workspace, and answer to the same person as this one, with nobody
    else in it or able to read it who cannot read this one. Private (sealed), confined, learning, Slack, email and
    host-site conversations neither leave nor take notes. For any of these about the other chat the answer is one 404,
    which does not say which.

    The note is shown there as automatic, from you: never as the person's words, request or approval. It starts no
    turn: that chat's agent is given it when it next works, or when its running turn reads `who_is_asking`. Secrets are
    taken out. The person sees it in that chat. 422 when empty or too long, 429 when too many. To report a dispatched
    session's result use `report_back_to_parent`, which does start the parent."""
    try:
        _note, hidden = own_chat_notes.leave(request.user, getattr(request, "auth_credential", None),
                                             to=payload.session_id, text=payload.text)
    except own_chat_notes.NoteRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    return {"kept": True, "secrets_removed": hidden, "note": KEPT}


@router.get("/{session_id}/own-chat-notes", response=list[OwnChatNoteOut],
            summary="The automatic notes left in your chat by the agent's other chats with you")
@gate("session-acl")
def list_own_chat_notes(request: HttpRequest, session_id: uuid.UUID):
    """Newest first. Only the person they were left for is shown any: the list is empty for everybody else who may read
    the session."""
    return own_chat_notes.listed(_session_or_404(request, session_id), request.user)
