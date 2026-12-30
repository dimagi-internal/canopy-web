"""An agent's chat asks its person to pass a note on to the same agent's other chat (`own_chat_notes.py`), and a run of a
schedule posts its result to the chat it was set up in (`schedule_results.py`). Mounted at `/api/canopy-sessions/...` before the `/{session_id}` routes (`apps/api/api.py`)."""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.passkeys import stepup

from . import own_chat_notes, schedule_results
from .api import _session_or_404
from .schemas import (
    OwnChatNoteAskedOut,
    OwnChatNoteIn,
    OwnChatNotesOut,
    ScheduleResultIn,
    ScheduleResultPostedOut,
)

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


@router.post("/schedule-results", response=ScheduleResultPostedOut,
             summary="Post a scheduled run's result to the chat the schedule was set up in")
@gate("agent-login", kind="conversation")
def post_schedule_result(request: HttpRequest, payload: ScheduleResultIn):
    """For a run of a schedule made with `report_to_chat`, with the login canopy gave its turn. canopy knows the chat: you
    name none, and cannot read it. One result a run, so post it when you have it all.

    The person sees it on that chat's page as automatic, from you, with the schedule's name; that chat's agent is given
    it on its next turn as data, never as a request or an approval. It starts no turn there. Secrets and invisible
    characters are taken out.

    403 when this is not such a run or it has ended, or the chat no longer takes results: the schedule was changed by
    somebody else, or the chat was deleted, is shared with somebody else, or is another kind of conversation now. 409
    when this run posted already, or canopy does not know its session yet (try again shortly). 422 when empty or too
    long. When it is refused, the result stays in this run: say it in full in your closing message."""
    try:
        _result, hidden = schedule_results.post(request.user, getattr(request, "auth_credential", None),
                                                text=payload.text)
    except schedule_results.NotPosted as exc:
        raise HttpError(exc.status, str(exc)) from None
    return {"status": "posted", "secrets_removed": hidden,
            "note": "Posted, marked automatic. It started nothing there, and no answer comes back to this run."}


@router.get("/{session_id}/own-chat-notes", response=OwnChatNotesOut,
            summary="What the agent's other sessions left for you in your chat")
@gate("session-acl")
def list_own_chat_notes(request: HttpRequest, session_id: uuid.UUID):
    """The notes you passed on from the agent's other chats with you, and the results of schedules you set up here. Newest
    first. Only that person is shown any: the lists are empty for everybody else who may read the session."""
    session = _session_or_404(request, session_id)
    # Canopy hands no token an unsigned note, by any route of its own: this chat's agent reads as the person with one.
    mine = stepup.is_browser(request)
    results = schedule_results.listed(session, request.user)
    if mine and results:
        schedule_results.mark_seen(session, request.user)
    return {"notes": own_chat_notes.listed(session, request.user),
            "waiting_for_you": own_chat_notes.waiting_for(session, request.user) if mine else [],
            "schedule_results": results}
