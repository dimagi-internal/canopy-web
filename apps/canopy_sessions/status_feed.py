"""Push the shared turn status onto a chat session's socket.

canopy's half of `harness.turn_status`: Slack renders that state to mrkdwn and
a button, this renders it to a frame the chat kit draws. Same eleven states,
same derivation, so a thread and a chat page can never disagree about whether
anything is happening.

Why a frame at all, when the client already knows it pressed send: because the
three states a client cannot possibly infer are the three that matter most —
its runner is offline, no runner is set up for this agent, its runner died
mid-turn. The web used to guess at the first by pulling the whole fleet list
and matching the runner BY NAME, which failed open whenever `GET /runners/`
omitted a retired runner; the embedded widget did not guess at all and simply
showed an empty panel until a reply arrived, which on an offline runner is
never.

The frame carries the whole status rather than a delta. It is small, it is
recomputed from rows on every send anyway, and a delta would need the client to
hold a correct prior — which a client that just connected does not have.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

from apps.harness.models import Turn
from apps.realtime.groups import publish, session_group

from . import session_state
from .models import Session

logger = logging.getLogger(__name__)

#: At most one fleet-wide sweep this often, across every web worker (a cache
#: lock, not a per-process one). Matches `slack.status.SWEEP_EVERY_SECONDS`,
#: and for the same reason: each run costs a `turn_reach` fleet query PER
#: unfinished session. It runs on canopy-web's off-request clock (`ticks`, from
#: CanopySessionsConfig.ready), every web process, under this one lock. The thing
#: it is watching for — a laptop that closed — does not need answering faster
#: than this.
SWEEP_EVERY_SECONDS = 15
SWEEP_LOCK = "canopy_sessions:turn_status_sweep"
#: How long after a turn ends the sweep keeps re-saying `idle` for its session
#: (`_resay_idle`). Past this, a page still showing "working" has been open and
#: untouched a long while, and its next connect corrects it.
RESAY_IDLE_FOR_SECONDS = 30 * 60
#: Leave a session alone this long after its turn ends, and after anything was
#: last typed into it on its laptop. A prompt typed straight into emdash makes no
#: Turn, and the laptop's engine flag reports it a report or two late: inside
#: this window the resolver can still read IDLE for a session that is working.
RESAY_IDLE_QUIET_SECONDS = 2 * 60


def status_for_session(session) -> dict | None:
    """The status of the ask this session is currently waiting on, or None.

    The session's LATEST turn, not its latest unfinished one: a finished turn is
    the honest answer to "what happened to what I sent" right up until something
    newer replaces it, and suppressing it would blank the line the moment a
    reply landed — exactly when a reader looks at it.
    """
    from apps.harness import turn_status as ts
    from apps.harness.models import Turn

    turn = (Turn.objects.select_related("agent", "claimed_by", "pinned_runner",
                                        "chat_session", "chat_session__agent")
            .filter(chat_session_id=session.pk).order_by("-created_at").first())
    if turn is None:
        # A session an agent or board turn ran in. Such a turn can be `done` seconds
        # in while the session works on, so only a failure says anything true here.
        turn = (Turn.objects.select_related("agent", "claimed_by", "pinned_runner")
                .filter(canopy_session_id=session.pk).order_by("-created_at").first())
        if turn is None or turn.status != Turn.FAILED:
            return None
    return ts.resolve(turn).as_dict()


def publish_for_turn(turn) -> None:
    """Fan this turn's status to everyone watching its session.

    Never raises. A status is an enhancement to a conversation that works
    without it, and this runs inside the runner's append path — the same rule
    `realtime.groups.publish` already follows.
    """
    session_id = turn.chat_session_id or (
        turn.canopy_session_id if turn.status == turn.FAILED else None)
    if not session_id:
        return
    try:
        from apps.harness import turn_status as ts

        payload = ts.resolve(turn).as_dict()
    except Exception:  # noqa: BLE001 — never break an append over a status line
        logger.exception("could not derive turn status for %s", turn.pk)
        return
    publish(session_group(session_id),
            {"type": "session.turn_status", "status": payload})
    if not payload.get("settled"):
        # The turn may have ended while this was being worked out (Stop pressed right after
        # sending): its "cancelled" frame then went out before this older one, and nothing
        # would correct a page left saying "queued". Read after publishing, so whichever
        # frame is last is the true one.
        ended = (Turn.objects.select_related("agent", "claimed_by", "pinned_runner",
                                             "chat_session", "chat_session__agent")
                 .filter(pk=turn.pk).exclude(status__in=list(Turn.NON_TERMINAL)).first())
        if ended is not None:
            publish_for_turn(ended)
            return
    if payload.get("settled"):
        publish_idle(session_id)
    from .queued_feed import publish_queued

    publish_queued(session_id)


def publish_idle(session_id) -> None:
    """Say `idle` on the session's activity channel when the session resolver
    agrees nothing is running (`session_state.activity`).

    The runner's live `session.activity` frames open and close "working", and they
    are never stored, so one that is missed leaves a watching client saying
    working. This closes it from the turn's own end, and from a laptop's report
    when its engine stops (`session_sync`). Never says `working`: the
    runner's frames are faster at that, and a laptop's engine flag lags the turn.
    """
    try:
        session = Session.objects.select_related("runner_binding__runner").get(pk=session_id)
        if session_state.activity(session) != session_state.IDLE:
            return
    except Exception:  # noqa: BLE001 — never break an append over the activity line
        logger.exception("could not derive activity for session %s", session_id)
        return
    publish(session_group(session_id), {
        "type": "chat.turn_event",
        "event": {"kind": "activity:idle", "seq": -1, "payload": {}},
        "turn_id": None,
    })


def publish_for_session(session_id) -> None:
    """Re-derive and fan out from a session id alone — the sweep's entry point,
    where the trigger is another runner's report rather than this turn moving."""
    from apps.harness.models import Turn

    turn = (Turn.objects.select_related("agent", "claimed_by", "pinned_runner",
                                        "chat_session", "chat_session__agent")
            .filter(chat_session_id=session_id).order_by("-created_at").first())
    if turn is not None:
        publish_for_turn(turn)


def sweep(*, force: bool = False) -> int:
    """Re-push the status of every session holding an unfinished turn.

    The clock for the one change that produces no event at all: a runner whose
    laptop closes simply stops heartbeating, and a dead runner cannot report its
    own death. So it runs on a clock (`ticks`), exactly as Slack's own sweep does —
    never on a runner's report, which would pay for the whole fleet's re-derivation
    inside that one runner's request.

    Scoped to non-terminal turns: a settled status cannot go stale.

    Throttled to one run per `SWEEP_EVERY_SECONDS` across the whole fleet —
    see that constant. `force` is for tests, which must not depend on whether
    a previous test happened to take the lock.
    """
    from django.core.cache import cache

    from apps.harness.models import Turn

    if not force and not cache.add(SWEEP_LOCK, 1, timeout=SWEEP_EVERY_SECONDS):
        return 0

    session_ids = (Turn.objects.filter(chat_session__isnull=False,
                                       status__in=list(Turn.NON_TERMINAL))
                   .values_list("chat_session_id", flat=True).distinct())
    n = 0
    for sid in session_ids:
        try:
            publish_for_session(sid)
        except Exception:  # noqa: BLE001 — one bad session must not stop the rest
            logger.exception("turn-status sweep failed for session %s", sid)
        n += 1
    _resay_idle()
    return n


def _resay_idle() -> None:
    """Say `idle` again for sessions whose turn ended recently.

    The runner's live `activity:working` / `activity:idle` frames are never
    stored, and the two backstops that close a run (`publish_idle` at the turn's
    end, and on the laptop's engine-stopped edge) each fire ONCE. A page that
    missed all three keeps drawing "Thinking…" over a finished reply until it
    reconnects — while the snapshot a reconnect reads says idle. Re-saying it
    on the sweep's clock closes that, and is idempotent: a client that already
    heard `idle` replaces it with `idle`. `publish_idle` still says nothing
    unless the session resolver agrees nothing is running.
    """
    now = timezone.now()
    quiet = now - timedelta(seconds=RESAY_IDLE_QUIET_SECONDS)
    ended = (Turn.objects.filter(chat_session__isnull=False,
                                 finished_at__gte=now - timedelta(seconds=RESAY_IDLE_FOR_SECONDS),
                                 finished_at__lte=quiet)
             .exclude(status__in=list(Turn.NON_TERMINAL))
             .values_list("chat_session_id", flat=True).distinct())
    open_turns = (Turn.objects.filter(chat_session__isnull=False, status__in=list(Turn.NON_TERMINAL))
                  .values_list("chat_session_id", flat=True))
    session_ids = (Session.objects.filter(pk__in=ended)
                   .exclude(pk__in=open_turns)
                   .exclude(runner_binding__last_interacted_at__gt=quiet)
                   .values_list("pk", flat=True))
    for sid in session_ids:
        try:
            publish_idle(sid)
        except Exception:  # noqa: BLE001 — one bad session must not stop the rest
            logger.exception("idle re-say failed for session %s", sid)
