"""Kind: pass one note on, from one of an agent's chats with you to another.

A chat that read malicious text could carry it into the agent's other chat, so the person both chats answer to reads every
note first. The rules between the two chats, and the note itself, are `apps/canopy_sessions/own_chat_notes.py`; this
kind is only how the person says yes or no. Filed by that module alone (`file`, registered at start-up), never by
`POST /api/approvals/`.

* PERSONAL and `browser_only`: that one person sees it, in their own browser. No token is shown it, since the chat it is
  for has one that reads as them; nor does the settings log keep its words (`kept_out`). That agent may still know of
  the note some other way: it may be able to read the chat it was written in.
* `step_up`: approved only with a passkey touch made for this request, in a browser, by a person. So no agent's login,
  no token (the person's own, a chat's, an act-as-you one) and no Slack button or alert can.
* The words are the agent's, so they are shown apart from canopy's (`evidence`), whole and as plain text. `execute` hands
  back what the request showed, and the note is passed on only if its text is the same.
* The yes passes the words on. It is no approval of what they ask for, and starts nothing.
"""
from __future__ import annotations

from apps.canopy_sessions import own_chat_notes
from apps.canopy_sessions.models import OwnChatNote, Session
from apps.common.schemas import StrictModel
from apps.workspaces.links import scoped_url

from . import Described, ExecError, Kind, KindError, register, user_by_pk

SLUG = "agent.own_chat_note"
#: What the request's plan says once the note's words were deleted with either chat's.
WORDS_GONE = "This note was deleted, with the words of a chat it was from or for"


class Params(StrictModel):
    note: int


def idempotency_key(note_id: int) -> str:
    """The one request a note is put to its person in."""
    return f"{SLUG}:{note_id}"


def _note(pk: int) -> OwnChatNote:
    note = (OwnChatNote.objects.select_related("person", "session__agent__workspace", "from_session")
            .filter(pk=pk).first())
    if note is None:
        raise KindError("that note is not there any more")
    return note


def _chat(session: Session) -> str:
    title = own_chat_notes.title_of(session)
    return f"{f'“{title}”' if title else 'a chat with no title'} {scoped_url(session.workspace_id, f'/sessions/{session.pk}')}"


@register
class AgentOwnChatNote(Kind):
    slug = SLUG
    label = "Pass a note on between two of your chats"
    params_model = Params
    needs = "the person both chats are with, with a passkey touch made for this request"
    does = ("Gives the agent, in another of its chats with you, the exact words it wrote in this one. It passes the words "
            "on as information, starts nothing, and approves nothing they ask for.")
    step_up = True
    personal = True
    own_route = True
    browser_only = True
    tells_asker_why = False

    def describe(self, p: Params) -> Described:
        note = _note(p.note)
        agent = note.session.agent
        name = agent.display_name
        return Described(
            workspace=note.session.workspace_id,
            # Both are sent out of canopy and to the chat that asked: neither names the other chat.
            title=f"Pass on a note from {name} to another of your chats",
            summary=f"{name} wrote a note in one of its chats with you, for another one. Read it before it goes.",
            plan=[f"{name} is given the note below in the chat {_chat(note.session)}",
                  f"It comes from the chat {_chat(note.from_session)}",
                  "It is given exactly the words quoted below, all of them, the next time it works there",
                  f"Your yes only passes the words on. It approves nothing they ask for: {name} still needs your yes "
                  "there for that"],
            if_declined=f"The note is never passed on. {name} is told so in the chat it wrote it in.",
            scopes=[f"agent:{agent.slug}"])

    def approvers(self, p: Params, d: Described) -> list:
        person = user_by_pk(_note(p.note).person_id)
        return [person] if person is not None else []

    def recipients(self, p: Params, d: Described) -> list:
        return self.approvers(p, d)

    def may_approve(self, user, p: Params, d: Described) -> bool:
        return bool(getattr(user, "is_authenticated", False) and user.is_active
                    and _note(p.note).person_id == user.pk)

    def lapsed(self, p: Params) -> str | None:
        gone = not OwnChatNote.objects.filter(pk=p.note).exists()
        return "the note was deleted, with the words of a chat it was from or for" if gone else None

    def execute(self, user, p: Params, request) -> dict:
        if request.idempotency_key != idempotency_key(p.note):
            raise ExecError("This approval is not the one filed for that note.")
        shown = [e.get("quote") or "" for e in request.evidence]
        if why := own_chat_notes.approve(p.note, user, shown=shown[0] if len(shown) == 1 else ""):
            raise ExecError(f"The note was not passed on, because {why}.")
        return {}

    def closed(self, p: Params, request) -> None:
        own_chat_notes.close(p.note)


def file(note: OwnChatNote) -> tuple[int, str]:
    """Put `note` to its person: the request's id and its page. In the caller's transaction."""
    from .. import cards, services  # noqa: PLC0415 — services imports this registry

    name = note.session.agent.display_name
    try:
        req, created = services.create(
            kind=SLUG, params={"note": note.pk}, requested_by_agent=note.session.agent,
            evidence=[{"quote": note.text, "who": f"{name}, in the chat it comes from"}], for_email=note.person.email,
            expires_in_hours=own_chat_notes.WAIT_HOURS, idempotency_key=idempotency_key(note.pk),
            session=note.from_session)
    except services.ApprovalError as exc:
        raise own_chat_notes.FilingRefused(str(exc)) from exc
    # A request made now, for this note: never one somebody filed under its key before.
    if not created or req.kind != SLUG or req.params != {"note": note.pk}:
        raise own_chat_notes.FilingRefused("another request already holds this note's key")
    # The person must be the one asked, and shown every character of it.
    if req.for_user_id != note.person_id or [e["quote"] for e in req.evidence] != [note.text]:
        raise own_chat_notes.FilingRefused("the request does not show its person the whole note")
    return req.pk, cards.page_url(req)
