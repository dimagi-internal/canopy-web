"""Work left on a machine by conversations that are already closed, looked for before it goes.

`runner_leave` moves the OPEN sessions of a leaving machine. A closed one can hold code nobody pushed
all the same: on 26 December 2026 a finished-looking session's only copy went with its machine. So a
leave is not done until each closed session of the machine has been looked at (`look`):

* **Asked first.** The machine tries to pack the session's folder, the git clones it made and what it
  put in its agent's held folder (`~/.<agent>/held/`), and says only whether anything there is
  nowhere else. The question rides `pack_checks`.
* **Work found: a copy is saved.** The session makes an ordinary quiet move (`handoff.py`) and stays
  closed. canopy-web holds the snapshot until someone decides (`handoff.undecided_q`); whoever writes in the session again
  gets it back in its folder. Its person is told (`attention_saved.py`).
* **No answer, an error, or a machine too old to say is never "nothing found".** The session then moves
  as if there were work: packing it is a second look. If that fails too, the old machine is kept and
  its person is told (`alerts_handoff.py`).
* **What cannot be copied keeps the machine too**: a sensitive conversation's files, which canopy-web
  never holds, or a session the new machine cannot take.

**A machine is not kept for these for ever: `HOLD_FOR`**, counted from when the problem was found, and
said to the person with the time it ends. After that the machine goes, with what is only there. The
cost is at most that long of one more machine at a time, and the next replacement waiting behind it.

Not looked at: a conversation whose content was deleted (its files are to go too), one that never
ran on this machine, and those of a machine that vanished, since nothing is left to ask.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.harness import runner_sync, sensitivity
from apps.harness.models import Runner, RunnerLeave

from . import lineage_api, transfer_requests
from .models import Session, SessionHandoff

logger = logging.getLogger(__name__)

#: The longest a machine waits for closed sessions' work that could not be saved: a long weekend.
HOLD_FOR = dt.timedelta(hours=72)
#: How many sessions a machine is asked about at once, how long it has for them, and how often it is asked.
BATCH = 10
WAIT = dt.timedelta(minutes=10)
MAX_ASKS = 2
#: The `pack_check` a runner's code reports once it answers for a closed session.
ANSWERS = 2

BRIEF = ("{source} was replaced while this conversation was closed, so its files were saved and brought here. "
         "Check the state above and wait.")
SENSITIVE = ("it is a private conversation, whose files canopy never copies, and its folder there holds, or may "
             "hold, work that is nowhere else")


def expired_q(now=None) -> Q:
    """For SessionHandoff: a closed session's, that has kept its machine for as long as one may."""
    return Q(closed_session=True, created_at__lt=(now or timezone.now()) - HOLD_FOR)


def keeps_until(h: SessionHandoff) -> dt.datetime:
    return h.created_at + HOLD_FOR


def sessions(runner: Runner):
    """The closed sessions that ran on `runner` and are still bound to it. One it already keeps
    (`_keep`) has been looked at."""
    from . import runner_leave  # noqa: PLC0415 — cycle: runner_leave looks through this module

    kept = SessionHandoff.objects.filter(source_runner=runner, closed_session=True, target_runner__isnull=True)
    return (Session.objects.filter(runner_binding__runner=runner, content_deleted_at__isnull=True)
            .exclude(runner_binding__session_key="")
            .exclude(pk__in=runner_leave.open_sessions(runner).values("pk"))
            .exclude(pk__in=kept.values("session_id")))


def to_look_at(leave: RunnerLeave) -> list[Session]:
    """Those `leave` has not finished with. None on a person's own computer, which canopy does not
    remove, nor past `HOLD_FOR` (a machine that stopped answering)."""
    if leave.runner.kind != Runner.CLOUD or timezone.now() - leave.started_at >= HOLD_FOR:
        return []
    done = [sid for sid, c in (leave.checks or {}).items() if c.get("closed") and c.get("done")]
    return list(sessions(leave.runner).exclude(pk__in=done).select_related("agent", "runner_binding__runner")
                .order_by("created_at"))


def look(leave: RunnerLeave) -> None:
    """Ask about the next closed sessions, and save the work of those that may hold some. The caller
    (`runner_leave.drain`) has locked `leave` and saves its `checks`."""
    now, checks, asking, waiting = timezone.now(), dict(leave.checks or {}), False, 0
    able = int(leave.runner.capabilities.get("pack_check") or 0) >= ANSWERS
    for s in to_look_at(leave):
        sid = str(s.pk)
        c = checks.get(sid) or {}
        c = c if c.get("closed") else {}
        if not c.get("answered_at") and able:
            if c and now - dt.datetime.fromisoformat(c["asked_at"]) < WAIT:
                waiting += 1
                continue
            if c.get("asks", 0) < MAX_ASKS:
                if waiting < BATCH and leave.runner.is_reachable:
                    checks[sid] = {"closed": True, "asked_at": now.isoformat(), "asks": c.get("asks", 0) + 1}
                    waiting, asking = waiting + 1, True
                continue
        if c.get("answered_at") and c.get("work") is False:
            checks[sid] = {**c, "done": True}
            continue
        try:
            with transaction.atomic():
                done = _save(leave, s, c.get("why") or "")
        except Exception:  # noqa: BLE001 — tried again on the next pass; the machine waits meanwhile
            logger.exception("leave of %s: could not save the work of closed session %s", leave.runner.name, sid)
            continue
        if done:
            checks[sid] = {"closed": True, "answered_at": now.isoformat(), **c, "done": True}
    leave.checks = checks
    if asking:
        runner_sync.bump(leave.runner_id)


NOTHING, SAVED, ONLY_THERE = "nothing", "saved", "only_there"


def outcomes(leave: RunnerLeave) -> dict[str, str]:
    """{session id: what was found}, for the closed sessions `leave` has finished with: `nothing` unsaved, `saved`
    (canopy-web holds a copy), or `only_there` (it could not be copied, or not yet). For the record that outlives
    the machine (`fleet_replacements._tally`)."""
    moves: dict[str, str] = {}
    for h in (SessionHandoff.objects.filter(source_runner=leave.runner, closed_session=True,
                                            created_at__gte=leave.started_at)
              .order_by("created_at").only("session_id", "capture_status")):
        moves[str(h.session_id)] = SAVED if h.capture_status == SessionHandoff.CAPTURED else ONLY_THERE
    looked = {sid: NOTHING for sid, c in (leave.checks or {}).items()
              if c.get("closed") and c.get("done") and c.get("work") is False}
    return {**looked, **moves}


def _save(leave: RunnerLeave, session: Session, why: str) -> bool:
    """Move a closed session's work off the machine, the session staying closed, or keep the machine
    for it. False to try again later."""
    from . import runner_leave  # noqa: PLC0415 — as in `sessions`

    if sensitivity.is_sensitive(session):
        _keep(leave, session, SENSITIVE)
        return True
    target, refused, later = runner_leave._movable(leave, session)
    if target is None:
        if not later:
            _keep(leave, session, f"it may hold work that is nowhere else, and could not be moved: {refused}")
        return not later
    try:
        with transaction.atomic():
            transfer_requests.request(
                session=session, runner_value=str(target.pk), user=leave.started_by, quiet=True, closed=True,
                brief=BRIEF.format(source=leave.runner.name), **runner_leave.as_whom(leave, session))
            h = session.handoffs.filter(source_runner=leave.runner).first()
            if h is None:
                raise ValueError("no move was made")
    except RuntimeError:
        return False    # a turn started in it: open again, so the leave moves it like any other
    except (LookupError, ValueError, FileExistsError) as exc:
        _keep(leave, session, f"it may hold work that is nowhere else, and could not be moved: {exc}")
        return True
    SessionHandoff.objects.filter(pk=h.pk).update(closed_session=True, work_of=lineage_api.work_person(session) or leave.started_by)
    if why:
        logger.info("leave of %s: closed session %s may hold work: %s", leave.runner.name, session.pk, why)
    return True


def _keep(leave: RunnerLeave, session: Session, why: str) -> None:
    """Record that `session`'s work is only on this machine: it is kept (`runner_leave.owes`) and its
    person told (`alerts_handoff`), until `HOLD_FOR`."""
    b = session.runner_binding
    SessionHandoff.objects.create(
        session=session, source_runner=leave.runner, closed_session=True, work_of=lineage_api.work_person(session) or leave.started_by,
        source_session_key=b.session_key, source_project=b.emdash_project or session.emdash_project or "",
        source_transcript_id=b.transcript_id, capture_status=SessionHandoff.NOT_ASKED, capture_note=why[:500],
        settled_at=timezone.now(), close_status=SessionHandoff.KEPT, close_error=why[:500])


# -- held folders no conversation answers for ----------------------------------------

def held_left(leave: RunnerLeave) -> list[str]:
    """What agents put in their held folders on this machine (`ada/ticket-1`) that no conversation of it
    took along. Nobody can be given it back by itself, so it keeps the machine, up to `HOLD_FOR`,
    for the machine's owner to look (`fleet_replacements._standing`)."""
    if timezone.now() - leave.started_at >= HOLD_FOR:
        return []
    here, taken = set(), set()
    said = [c.get("held") or {} for c in (leave.checks or {}).values() if c.get("closed")]
    said += [{"mine": m.get("held") or [], "others": m.get("held_others") or []} for m in
             SessionHandoff.objects.filter(source_runner=leave.runner, manifest__isnull=False)
             .values_list("manifest", flat=True)]
    for x in said:
        taken |= set(x.get("mine") or [])
        here |= set(x.get("others") or [])
    return sorted(here - taken)


def saved(user):
    """The closed sessions' work canopy-web holds for `user`, until someone writes in the session: those
    closed when their machine left, and idle ones that moved quietly and were closed since."""
    return (SessionHandoff.objects.filter(SessionHandoff.parked_q(), capture_status=SessionHandoff.CAPTURED,
                                          archive__isnull=False)
            .filter(Q(closed_session=True, work_of=user)
                    | Q(closed_session=False, session__status=Session.ARCHIVED, session__created_by=user))
            .select_related("session__agent", "source_runner").order_by("-created_at"))
