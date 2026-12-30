"""An agent's chat asks its person to pass a note on to the same agent's other chat (`own_chat_notes.py`). Mounted at
`/api/canopy-sessions/...` before the `/{session_id}` routes (`apps/api/api.py`)."""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.passkeys import stepup

from . import own_chat_notes
from .api import _session_or_404
from .schemas import OwnChatNoteAskedOut, OwnChatNoteIn, OwnChatNotesOut

router = Router(auth=session_auth, tags=["chat"])

ASKED = ("Not passed on yet. The person you work for has been sent it, and that chat's agent is given it only once they "
         "have read it and approved it at approve_url, with their passkey. Give them that link. This conversation is "
         "told what they answered; no answer comes back from the other chat by itself.")


@router.post("/own-chat-notes", response=OwnChatNoteAskedOut,
             summary="Ask your person to pass a note on to another of your own chats with them")
@gate("agent-login", kind="conversation")
def leave_note_in_own_chat(request: HttpRequest, payload: OwnChatNoteIn):
    """Tell another chat of yours something it needs: a shared server is free, the person decided something here. For
    an agent, from inside its running turn, with the login canopy gave that turn (403 otherwise).

    The other chat must be yours, open, in the same workspace, and answer to the same person as this one, with nobody
    else in it or able to read it who cannot read this one. Private (sealed), confined, learning, Slack, email and
    host-site conversations neither leave nor take notes. For any of these about the other chat the answer is one 404,
    which does not say which.

    Every note waits for the person: they read its exact words and approve it with their passkey at `approve_url`, or
    decline it, and it goes no further if they do neither within three days. Their yes passes the words on and approves
    nothing the words ask for. Then that chat's agent is given it, as yours, when it next works or its running turn
    reads `who_is_asking`; it starts no turn there. Secrets and invisible characters are taken out. 422 when empty or
    too long, 429 when too many. To report a dispatched session's result use `report_back_to_parent`, which needs no
    yes and does start the parent."""
    try:
        _note, hidden, page = own_chat_notes.leave(request.user, getattr(request, "auth_credential", None),
                                             to=payload.session_id, text=payload.text)
    except own_chat_notes.NoteRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    return {"status": "waiting_for_their_yes", "approve_url": page, "secrets_removed": hidden, "note": ASKED}


@router.get("/{session_id}/own-chat-notes", response=OwnChatNotesOut,
            summary="The notes you passed on to your chat from the agent's other chats with you")
@gate("session-acl")
def list_own_chat_notes(request: HttpRequest, session_id: uuid.UUID):
    """Newest first. Only the person who passed them on is shown any: the list is empty for everybody else who may read
    the session."""
    session = _session_or_404(request, session_id)
    # Canopy hands no token an unsigned note, by any route of its own: this chat's agent reads as the person with one.
    mine = stepup.is_browser(request)
    return {"notes": own_chat_notes.listed(session, request.user),
            "waiting_for_you": own_chat_notes.waiting_for(session, request.user) if mine else []}
