"""An agent's turn ends and waits for a pull request (`pr_watches.py`). Mounted at `/api/canopy-sessions/...` before
the `/{session_id}` routes (`apps/api/api.py`)."""
from __future__ import annotations

import datetime as dt

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate

from . import pr_watches
from .schemas import (
    PullRequestIn,
    PullRequestSeenIn,
    PullRequestWatchIn,
    PullRequestWatchOut,
    PullRequestWatchStoppedOut,
    WakeUpIn,
    WakeUpOut,
    WorkflowRunWatchIn,
    WorkflowRunWatchOut,
    WorkflowRunWatchStopIn,
)

router = Router(auth=session_auth, tags=["chat"])

WATCHING = ("Finish what does not depend on it, say in your reply what you are waiting for and what is left, and end "
            "your turn. canopy starts this conversation's next turn once, when the wait is over. Do not also wait here.")
MOVED = ("This took the place of the time set before, {was:%Y-%m-%d %H:%M} UTC: a conversation keeps one. If that was for "
         "something else, set it again in the turn this one starts. ")
SETTLED = "There is nothing to wait for, so no wait was set: go on now."
FAILED = ("A check it must pass has already failed, so it will not merge as it is and no wait was set: {link} Fix that "
          "or run it again, then set the wait again.")


@router.post("/pull-request-watches", response=PullRequestWatchOut,
             summary="End your turn and be started again when a pull request is settled")
@gate("agent-login", kind="conversation")
def watch_pull_request(request: HttpRequest, payload: PullRequestWatchIn):
    """Instead of holding your turn open for a merge queue or a deploy: set this, then end your turn. canopy starts
    your next turn in this same conversation when the pull request merges, is closed, conflicts, fails a check it must
    pass or leaves the merge queue unmerged, with `until: deployed` when a deploy that began after the merge finished, and at
    the latest after `hours`. The message says which, with the link. You are started once; setting it again for the
    same pull request changes the wait you have. `watching: false` when there is nothing to wait for: it is settled
    already, or a check it must pass has already failed.

    For an agent, from inside its running turn, with the login canopy gave that turn (403 otherwise): the conversation
    is that turn's own. The next turn answers to the person this one is for, as a schedule you set up for them would,
    and 403 says why when you could not set one up. Public repositories only (422). 409 while canopy does not know
    the turn's conversation yet, or when it already waits for ten."""
    try:
        watch, end = pr_watches.register(
            request.user, getattr(request, "auth_credential", None), repo=payload.repo, number=payload.number,
            until=payload.until, workflow=payload.workflow, hours=payload.hours)
    except pr_watches.WatchRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    where = f"https://github.com/{payload.repo.strip().lower()}/pull/{payload.number}"
    if watch is None:
        return {"watching": False, "outcome": end.outcome, "link": where, "until": payload.until,
                "note": FAILED.format(link=end.link) if end.outcome == pr_watches.CHECK_FAILED else SETTLED}
    return {"watching": True, "link": where, "until": watch.until, "expires_at": watch.expires_at, "note": WATCHING}


@router.post("/pull-request-watches/stop", response=PullRequestWatchStoppedOut,
             summary="Take back your conversation's wait for a pull request")
@gate("agent-login", kind="conversation")
def stop_watching_pull_request(request: HttpRequest, payload: PullRequestIn):
    """canopy no longer starts this conversation for that pull request. For an agent, from inside its running turn.
    `stopped: false` when it was not waiting for it."""
    try:
        stopped = pr_watches.stop(request.user, getattr(request, "auth_credential", None), repo=payload.repo,
                                  number=payload.number)
    except pr_watches.WatchRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    return {"stopped": stopped}


@router.post("/pull-request-watches/seen", response=PullRequestWatchStoppedOut,
             summary="Say that you have seen a pull request merged or deployed")
@gate("agent-login", kind="conversation")
def saw_pull_request(request: HttpRequest, payload: PullRequestSeenIn):
    """Takes back the wait that would only start this conversation again to tell it the same. `merged` leaves a wait for
    the deploy as it is; `deployed` takes back both. `canopy wait` calls it for you. For an agent, from inside its running
    turn. `stopped: false` when there was no such wait."""
    try:
        stopped = pr_watches.seen(request.user, getattr(request, "auth_credential", None), repo=payload.repo,
                                  number=payload.number, until=payload.until, workflow=payload.workflow)
    except pr_watches.WatchRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    return {"stopped": stopped}


@router.post("/workflow-run-watches", response=WorkflowRunWatchOut,
             summary="End your turn and be started again when a workflow run is over")
@gate("agent-login", kind="conversation")
def watch_workflow_run(request: HttpRequest, payload: WorkflowRunWatchIn):
    """Instead of holding your turn open for a long workflow run, like a test you started by hand: set this, then end your
    turn. canopy starts your next turn in this same conversation when the run is over, or after `hours` at the latest, and
    the message says whether it passed. You are started once; setting it again for the same run changes the wait you have.
    `watching: false` when the run is over already. For a pull request or its deploy use `watch_pull_request`.

    For an agent, from inside its running turn, with the login canopy gave that turn (403 otherwise); the next turn
    answers to the person this one is for, as a schedule you set up for them would, and 403 says why when you could not
    set one up. Public repositories only (422). 409 while canopy does not know the turn's conversation yet, or when it
    already waits for ten things."""
    try:
        watch, end = pr_watches.register_run(request.user, getattr(request, "auth_credential", None), repo=payload.repo,
                                             run_id=payload.run_id, hours=payload.hours)
    except pr_watches.WatchRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    where = f"https://github.com/{payload.repo.strip().lower()}/actions/runs/{payload.run_id}"
    if watch is None:
        return {"watching": False, "outcome": end.outcome, "link": where, "note": SETTLED}
    return {"watching": True, "link": where, "expires_at": watch.expires_at, "note": WATCHING}


@router.post("/workflow-run-watches/stop", response=PullRequestWatchStoppedOut,
             summary="Take back your conversation's wait for a workflow run")
@gate("agent-login", kind="conversation")
def stop_watching_workflow_run(request: HttpRequest, payload: WorkflowRunWatchStopIn):
    """canopy no longer starts this conversation for that run. For an agent, from inside its running turn.
    `stopped: false` when it was not waiting for it."""
    try:
        stopped = pr_watches.stop(request.user, getattr(request, "auth_credential", None), repo=payload.repo,
                                  number=payload.run_id)
    except pr_watches.WatchRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    return {"stopped": stopped}


@router.post("/wake-up", response=WakeUpOut, summary="End your turn and be started again at a time")
@gate("agent-login", kind="conversation")
def wake_me_later(request: HttpRequest, payload: WakeUpIn):
    """Instead of holding your turn open for something that takes a while and that no other wait covers: a learning run
    you started, a job that runs every fifteen minutes. Set this, then end your turn: canopy starts your next turn in
    this same conversation then, once. Setting it again moves it. For a pull request or its deploy use
    `watch_pull_request` and for a workflow run `watch_workflow_run`, which know when it is over; for something that repeats, a schedule.

    For an agent, from inside its running turn, with the login canopy gave that turn (403 otherwise); the next turn
    answers to the person this one is for, as a schedule you set up for them would, and 403 says why when you could not
    set one up. 409 when this conversation was started so twelve times in a day already, waits for ten things, or is not
    known to canopy yet."""
    try:
        watch = pr_watches.wait_for_a_time(request.user, getattr(request, "auth_credential", None), minutes=payload.minutes)
    except pr_watches.WatchRefused as exc:
        raise HttpError(exc.status, str(exc)) from None
    if watch is None:
        return {"note": "No time is set now."}
    moved = MOVED.format(was=watch.replaced.astimezone(dt.UTC)) if watch.replaced else ""
    return {"at": watch.expires_at, "note": moved + WATCHING}
