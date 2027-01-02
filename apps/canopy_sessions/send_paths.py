"""The one send preamble every chat send path shares.

A chat send reaches `send.send_message` through several send paths — the REST
send, the chat socket, an app view's `ui/message`, the contact API (and its app
views), and Slack. Each used to repeat the same preamble: stamp the site's runner
requirements, cap the client nonce, send, turn a refusal into a 422, run the dev
stub inline. `send_from` does it once; what genuinely differs between paths is a
row of `SEND_PATHS` or an explicit argument, never a copy.

What stays with each path: who may send (its own ACL query), the initiator
(each path knows its own asker), and path-only follow-ups (the REST send clears
the sender's server draft; Slack posts its own acknowledgement).

One rule is here, not in the path: a SENSITIVE conversation takes a message only
from one of its own people on one of its chat surfaces — the gate that reads it
back (`sensitivity.reads_content`). Whoever may not read what the agent answers may
not steer it either, and a send never makes the sender the key's holder
(`NotInIt`). Every path passes the surface it is (`chat_surface`).
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass

from ninja.errors import HttpError

from apps.harness import clis, sensitivity, turn_status

from . import caller_conversation, services
from . import send

#: The client nonce is capped where it is used, not in the schemas, so the
#: request models (and `generated.ts`) stay unbounded `str`s.
CLIENT_ID_MAX = 100


@dataclass(frozen=True)
class SendPath:
    # A refused send (`ValueError`: an unplaceable runner, a forbidden pin) is a
    # 422 on an HTTP path; elsewhere it propagates to the path's own handler.
    http: bool
    # Run the dev/test stub inline (`send.maybe_execute_inline`). Slack never
    # has: its thread is answered by the status line, posted off the enqueue
    # signal, and its tests rely on the turn staying queued.
    inline: bool
    # canopy's own chat: a whole-agent turn is refused in a caller's conversation
    # (`caller_conversation.refuse`). Slack has already moved that person to a thread of
    # their own; a contact's page and canopy's own message have nowhere to send one on to.
    own_chat: bool = False


SEND_PATHS = {
    "rest": SendPath(http=True, inline=True, own_chat=True),
    "socket": SendPath(http=False, inline=True, own_chat=True),
    "app_view": SendPath(http=True, inline=True, own_chat=True),
    "contact": SendPath(http=True, inline=True),
    "contact_app_view": SendPath(http=True, inline=True),
    "slack": SendPath(http=False, inline=False),
    # A person's own question, sent again as they approve it (`host_grants.kept_questions`).
    "approved": SendPath(http=False, inline=True, own_chat=True),
    "canopy": SendPath(http=False, inline=False),   # canopy's own message (`child_failed`)
}


class NotInIt(PermissionError):
    """A send into a sensitive conversation from someone not in it, or through a
    path that is not its chat surface (a PAT, MCP, a minted session, Slack)."""

    def __init__(self, session=None):
        super().__init__(not_in_it_message(session))


def not_in_it_message(session) -> str:
    """What every send path says to someone a sensitive conversation takes nothing from."""
    from apps.agents import refusals  # noqa: PLC0415 — the agents app imports this one

    return refusals.make(refusals.Code.NOT_IN_SENSITIVE, agent=getattr(session, "agent", None),
                         session=session).message


def send_from(
    path: str, *, session, text: str, user, initiator, runner_requirements, chat_surface: bool,
    client_id: str | None = "", context: dict | None = None, **send_kwargs,
):
    """Send `text` into `session` through the send path `path`; returns `(message, turn)`.

    `runner_requirements`: the floor a site's token carries (`sensitive_data`), unioned into
    the session BEFORE the send so the turn is routed under it — never lifting
    one already set. REQUIRED, with no default: every path that can be reached
    through a site's token must pass the token's requirements, and a path that
    cannot (Slack) says `()` out loud. A default once let the signed-in app-view
    path send a sensitive-data site's member's turn with no floor at all. `context`: request provenance to bind around the send for a
    path with no HTTP request behind it (the socket; `apps/common/request_context`).
    Everything else (`placement`, `origin`, `origin_ref`, `parent`, ...) is
    `send.send_message`'s own. `chat_surface`: whether this request is a person's
    chat surface (`sensitivity.request_is_chat_surface` / `scope_is_chat_surface`),
    REQUIRED for the same reason.

    NotInIt (403 on an HTTP path) for a sensitive conversation `reads_content`
    refuses this sender. `caller_conversation.CallerConversation` (409) on canopy's own chat
    paths for a whole-agent turn in a caller's conversation, before anything is written."""
    spec = SEND_PATHS[path]
    if spec.own_chat:
        caller_conversation.refuse(session, initiator=initiator, requested=send_kwargs.get("capability"))
    try:
        # A send that would make the conversation private where it can hold no key is
        # refused before anything changes (`refuse_keyless`): no blanked history.
        services.add_runner_requirements(session, runner_requirements, refuse_keyless=True)
    except ValueError as exc:
        if not spec.http:
            raise
        raise HttpError(422, str(exc)) from None
    # Held to an agent CLI its agent no longer runs: refused, not queued forever.
    if (why := clis.conversation_refusal(session)) is not None:
        if not spec.http:
            raise ValueError(why)
        raise HttpError(422, why)
    contact = getattr(initiator, "contact", None)
    if not sensitivity.reads_content(session, chat_surface=chat_surface,
                                     user=None if contact is not None else user, contact=contact):
        if not spec.http:
            raise NotInIt(session)
        raise HttpError(403, not_in_it_message(session))
    if context is not None:
        from apps.common import request_context

        bound = request_context.bound(context)
    else:
        bound = nullcontext()
    try:
        with bound:
            message, turn = send.send_message(
                session=session, text=text, user=user,
                client_id=(client_id or "")[:CLIENT_ID_MAX], initiator=initiator,
                **send_kwargs,
            )
    except ValueError as exc:
        if not spec.http:
            raise
        raise HttpError(422, str(exc)) from None
    if spec.inline:
        send.maybe_execute_inline(turn)
    return message, turn


def not_run_note(turn) -> str:
    """What a send's answer says when its sender may not use the agent, so a caller that is not watching the
    conversation does not wait for a reply that cannot come; "" otherwise."""
    why = turn_status.not_open_to_sender(turn) if turn is not None else None
    return f"Not run: {why}" if why else ""
