"""`/api/me/attention/` — what is waiting on you, in one list.

A user-level view (`/api/me/…`): the caller's own list across every workspace
they are in, read once per organisation (`wsvc.each_organisation`)
and labelled with each row's `organisation`, so no client fans out or merges.
Pinned — `/api/w/<ws>/me/attention/` — it is that workspace and the ones below
it you are in. The same rule everywhere a person is asked for something: Home
reads it, MCP serves it as a tool, any client can.
"""
from __future__ import annotations

from dataclasses import asdict

from django.http import HttpRequest
from ninja import Router

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.workspaces import services as wsvc

from . import services
from .schemas import AttentionOut, AttentionRowOut, HideIn, HideOut

router = Router(auth=session_auth, tags=["attention"])


@router.get("/", response=AttentionOut, summary="What is waiting on you")
# the caller's own list; each source applies its own gate: tasks by the board filter, access requests by
# members.manage
@gate("self")
def list_attention(request: HttpRequest) -> AttentionOut:
    """Everything waiting on the caller in scope — tasks asking you to decide or
    parked on you, requests to join a workspace you manage, sign-offs, sessions
    handed to you to take over (`session_handoff`, until closed), sessions an agent runs for you
    that are blocked until somebody answers (`session_blocked`), those that finished after the
    conversation that sent them was closed (`session_finished`, until you open or close it), work saved from a closed session
    whose computer was replaced (`saved_work`), a scheduled run's result
    in a chat you have not opened since (`schedule_result`), work you asked for by email
    whose session was closed while it waited (`wait_stopped`), a task that waits for
    your own computer (`computer_task`), a few yes-or-no
    questions from learning that are yours to answer (`learning_question`) — as `now`
    (something happened in the last few days), `quiet` (nothing has for a while)
    and `hidden` (taken off your list by you; each returns when something new
    happens on it). Newest first. Branch on each row's `state` (asking,
    your_move); `reason` is display text. Other sessions are not listed here: the
    sessions you started are `/api/me/sessions/` rows with `started_by_you`."""
    groups = services.attention(request)
    roots = wsvc.tree_roots({i.workspace for v in groups.values() for i in v})
    return AttentionOut(**{
        k: [AttentionRowOut(**asdict(i), organisation=roots.get(i.workspace, i.workspace)) for i in v]
        for k, v in groups.items()
    })


@router.post("/hide", response=HideOut, summary="Hide things from your list without deciding them")
@gate("self", kind="action")  # a person setting things aside on their OWN list: nothing is decided or sent
def hide_attention(request: HttpRequest, payload: HideIn) -> HideOut:
    """Takes `keys` off your own list and nothing more: no task is closed,
    approved or declined, no chat is ended, nothing is sent, and the agent is not
    told. Each returns when something new happens on it, or after `days` when
    given."""
    return HideOut(count=services.hide(request.user, payload.keys, days=payload.days))


@router.delete("/hide/{key}", response=HideOut, summary="Put something you hid back on your list")
@gate("self", kind="action")  # a person setting things aside on their OWN list: nothing is decided or sent
def unhide_attention(request: HttpRequest, key: str) -> HideOut:
    return HideOut(count=int(services.unhide(request.user, key)))
