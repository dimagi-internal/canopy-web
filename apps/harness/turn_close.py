"""The one way a turn reaches a terminal status: `close_turn`.

Every terminal transition — a runner's finish, a lease that ran out, a queued
turn stopped, a rider ending with the turn it rode, an admission rule refusing
a queued turn, a stranded turn Slack moved off a dead box — is a conditional
UPDATE plus the same side effects: the turn's agent logins revoked, a status
line on its ledger, one `turn.finished` analytics fact, its riders ended, the
chat hooks, a schedule nag discharged, a drill resolved, the debugger told. A
copy of that list per path is how stops, riders, refusals and moved turns came
to be missing from analytics; so the list lives here once, and a path that
deliberately skips a hook says so with an explicit argument.

No transaction of its own: it runs inside the caller's, exactly as the inline
copies did. Hooks that send anything outward (push, admission notices) defer
to `on_commit` themselves.
"""
from __future__ import annotations

from collections.abc import Iterable

from django.db import transaction
from django.utils import timezone

from .ledger import append_events
from .models import RunnerDrill, Turn
from .signals import turn_closed


def close_turn(
    turn: Turn,
    status: str,
    note: str | None = None,
    *,
    from_states: Iterable[str],
    where: dict | None = None,
    now=None,
    ledger: bool = True,
    event: dict | None = None,
    riders: bool = True,
    chat_hooks: bool = True,
    drill_summary: str | None = None,
    auto_debug: bool = True,
    canopys_note: bool = False,
) -> bool:
    """Move `turn` to terminal `status` if it is still in `from_states` (and
    matches `where`), then fire every hook a terminal transition owes.

    Returns True when this call made the transition; False when the guard
    missed (someone else moved the turn first), in which case nothing is
    written. `turn` is refreshed from the database either way.

    `note` is written to `result_note` when given; None leaves it as it was.
    `ledger=False` skips the status line, for a caller that writes its own
    (admission's `_fire`, shared with refusals that never pass through here);
    `event` adds keys to the status line. `drill_summary`, when given, fails
    the turn's RunnerDrill if it is still pending (a no-op for a non-drill).
    `canopys_note`: the note is canopy's own refusal, holding nothing the turn read,
    so a sensitive turn keeps it as a refusal at the enqueue does (`_apply_capability`).
    """
    if status not in Turn.TERMINAL:
        raise ValueError(f"close_turn needs a terminal status, got {status!r}")
    now = now or timezone.now()
    fields = {"status": status, "finished_at": now}
    if note is not None:
        fields["result_note"] = note
    from . import sensitivity

    sensitive = sensitivity.is_sensitive(turn)
    if sensitive:
        # Metadata only: the prompt was held only until the
        # turn ended, and the note is withheld -- an error can quote what was read.
        fields["prompt"] = ""
        if note and not canopys_note:
            fields["result_note"] = sensitivity.withheld_note(note)
    updated = Turn.objects.filter(pk=turn.pk, status__in=list(from_states), **(where or {})) \
        .update(**fields)
    turn.refresh_from_db()
    if not updated:
        return False
    if sensitive and turn.home_session_id:
        _forget_the_page(turn)
    if sensitive and turn.chat_session_id:
        # Its files' agent copy was held for this turn alone, like its prompt.
        from apps.canopy_sessions import private_attachments  # noqa: PLC0415 — harness ↛ chat at import

        private_attachments.forget_turn(turn)

    # Whatever runs this turn has stopped: its agent logins die now.
    from .turn_agent_tokens import revoke_for_turn

    revoke_for_turn(turn.pk)
    turn_closed.send(sender=Turn, turn=turn)   # work that ends with its turn (a brain run)
    if ledger:
        payload = {"status": status}
        if note is not None:
            payload["result_note"] = note
        append_events(turn, [{"kind": "status", "payload": {**payload, **(event or {})}}])

    from apps.events import activity

    activity.for_turn(activity.TURN_FINISHED, turn, at=now)

    if riders:
        close_riders(turn, now=now)

    if turn.chat_session_id:
        # A mail thread's anchor session retires once nothing on it is live
        # (apps/harness/mail_anchor.py); a no-op for any other session.
        from . import mail_anchor  # noqa: PLC0415 — cycle: mail_anchor -> session_sync -> harness services

        mail_anchor.retire_later(turn.chat_session_id)

    if chat_hooks and turn.chat_session_id:
        from .session_sync import end_turns_ask, logger

        # "Your chat is done" (apps/push arms its quiet-timer). Never allowed to
        # fail the close.
        try:
            from .signals import session_turn_finished

            session_turn_finished.send(sender=Turn, turn=turn)
        except Exception:  # noqa: BLE001
            logger.exception("session_turn_finished receiver failed for turn %s", turn.pk)
        # The box that held this turn's ACP ask open has let go of it (or is
        # gone, and nothing else would ever retract the dialog it left).
        end_turns_ask(turn)

    # A move of the conversation asked for from inside this turn is made now, before
    # anything below decides where the session goes. After commit, and it never raises.
    if turn.home_session_id:
        from apps.canopy_sessions import transfer_requests  # noqa: PLC0415 — canopy_sessions imports harness

        transaction.on_commit(lambda pk=turn.pk: transfer_requests.after_turn(pk))

    # A session nobody attended settles once its turn is done: archived when clearly
    # finished, handed to its person when it asks something, else left alone
    # (apps/canopy_sessions/housekeeping.py). After commit, and it never raises.
    if status == Turn.DONE and turn.home_session_id:
        from apps.canopy_sessions import housekeeping  # noqa: PLC0415 — canopy_sessions imports harness

        transaction.on_commit(lambda pk=turn.pk: housekeeping.settle_after_turn(pk))

    # A session on a LEAVING box moves the moment its turn ends (after the settle
    # above, which may close it instead). After commit, and it never raises.
    if turn.claimed_by_id and turn.home_session_id:
        from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

        transaction.on_commit(lambda pk=turn.pk: runner_leave.after_turn(pk))
        # And off a laptop parked at its usage cap, when the pause holds it up.
        from apps.canopy_sessions import cap_pause  # noqa: PLC0415 — canopy_sessions imports harness

        transaction.on_commit(lambda pk=turn.pk: cap_pause.after_turn(pk))

    # A finished scheduled occurrence discharges any open nag for its schedule —
    # you no longer owe attention to a slot that has since completed.
    if status == Turn.DONE:
        sid = (turn.origin_ref or {}).get("schedule_id")
        if sid:
            from . import schedule_turns  # its re-export is the seam tests patch

            schedule_turns.resolve_schedule_nags(sid)

    # A job that failed or was lost is the schedule's people's to hear about: a nag with
    # no re-run on approval (`schedule_turns._raise_job_nag`).
    if turn.job and status in (Turn.FAILED, Turn.LOST):
        from . import schedule_turns  # noqa: PLC0415 — schedule_turns reaches services, which imports this

        schedule_turns.job_ended_badly(turn)

    # A drill is identified by its RunnerDrill FK, not its origin (drills are
    # ordinary `api` turns that name a runner); the filter no-ops otherwise.
    # Scoped to OUTCOME_PENDING so a drill its agent already reported on is
    # never clobbered.
    if drill_summary is not None:
        RunnerDrill.objects.filter(turn=turn, outcome=RunnerDrill.OUTCOME_PENDING).update(
            outcome=RunnerDrill.OUTCOME_FAIL, summary=drill_summary, finished_at=now)

    # A turn that really ENDED failed starts a debugger turn (apps/harness/
    # auto_debug.py decides: FAILED always, LOST only when CANOPY_AUTO_DEBUG_LOST
    # is on; never a drill, a human's stop, or a debug turn of its own). Never
    # raises: a debug turn is never worth a failed close.
    if auto_debug and status in (Turn.FAILED, Turn.LOST):
        from . import auto_debug as debugger

        debugger.on_turn_failed(turn)
    return True


def _forget_the_page(turn: Turn) -> None:
    """A sensitive conversation's page state (what the person's screen shows — a
    patient's name in a filter, say) is kept only while a turn of it may read it
    (`current_page`): once its last live turn ends it is forgotten, and the panel
    declares the page again before its next send."""
    from . import sensitivity  # noqa: PLC0415 — as close_turn: sensitivity reads harness models

    conversation_id = turn.home_session_id
    if Turn.objects.filter(sensitivity.turns_of_q(conversation_id),
                           status__in=list(Turn.NON_TERMINAL)).exists():
        return
    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — harness ↛ chat at import

    Session.objects.filter(pk=conversation_id).exclude(page_state={}).update(page_state={})


def _queue_undelivered_riders(turn: Turn) -> None:
    from .requeue import back_in_queue  # noqa: PLC0415 — only a turn with riders needs these
    from .turn_agent_tokens import revoke_for_turn  # noqa: PLC0415

    for rider in Turn.objects.filter(rides_turn=turn, status=Turn.CLAIMED, session_key=""):
        with transaction.atomic():   # nobody claims it before its logins are revoked
            queued = Turn.objects.filter(
                pk=rider.pk, status=Turn.CLAIMED, session_key="", rides_turn=turn,
            ).update(**back_in_queue(rides_turn=None))
            if queued:
                revoke_for_turn(rider.pk)
        if queued:
            rider.refresh_from_db()
            append_events(rider, [{"kind": "status", "payload": {
                "status": Turn.QUEUED, "detail": "the running turn ended before this reached it"}}])


def close_riders(turn: Turn, status: str | None = None, *, now=None) -> None:
    """The follow-ups delivered into `turn` end when it does, the same way
    (`status`, default the turn's own — finish_turn's sessionless requeue passes
    FAILED while the turn itself goes back to the queue).

    They were typed into its session, so they have no life of their own: the
    agent answered them in this turn's reply, or the turn's failure/stop took
    them with it. Closed here rather than through `finish_turn`, whose
    sessionless requeue would re-type a message that was already delivered.
    No chat hooks: the turn they rode already armed the push and retracted the
    ask. An agent or project turn has no chat to do that for, so there the newest
    rider runs them, once. No debugger (its failure is the turn's, already reported).

    One its box never put in (still CLAIMED: both runners start a rider before or as the
    agent gets it) was waiting for this turn to start, so it goes back to the queue: ended
    here, a person's message would be lost. Not after a stop, which was for it too."""
    from .routing import EXECUTING

    status = status or turn.status
    if status != Turn.CANCELLED:
        _queue_undelivered_riders(turn)
    note = f"delivered into the running turn {str(turn.pk)[:8]} — {status}"
    ending = list(Turn.objects.filter(rides_turn=turn, status__in=EXECUTING).order_by("created_at"))
    for rider in ending:
        close_turn(rider, status, note, from_states=EXECUTING, now=now,
                   event={"rode": str(turn.pk)}, riders=False,
                   chat_hooks=turn.chat_session_id is None and rider is ending[-1],
                   auto_debug=False)
