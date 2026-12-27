"""Before a run is stopped to move its session, could its files be packed at all?

A machine that leaves stops what still runs past its time limit (`runner_leave._cut_off`). If
the files then turn out not to fit, the work has been interrupted for a move that loses some
of it. So the machine is asked to try the packing while the run goes on, and the run is stopped
only after it said yes. A no lets the run go on, says why, and is asked again later: once the
run ends by itself its session moves as an idle one does.

Kept on the leave (`RunnerLeave.checks`), which the caller has locked. Only a runner whose code
answers is asked (`capabilities["pack_check"]`); one that stays silent does not keep its run.

The same question, marked `closed`, asks whether a CLOSED session of the machine holds work that is
nowhere else. `closed_work.py` asks it and acts on the answer; there, silence counts as "maybe".
"""
from __future__ import annotations

import datetime as dt

from django.db import transaction
from django.utils import timezone

from apps.harness import runner_sync
from apps.harness.models import RunnerLeave

from .models import RunnerBinding

#: How long a machine has to answer (a pack may take 150 seconds), and how many times it is asked.
WAIT = dt.timedelta(minutes=3)
MAX_ASKS = 2
#: How long a yes stands, and how long after a no it is asked again.
GOOD_FOR = dt.timedelta(minutes=10)
AGAIN = dt.timedelta(minutes=10)

CHECKING = "past the time limit: checking that its files can be moved whole before its run is stopped"
NOT_WHOLE = "its run goes on: stopping it now would lose work, as its files cannot be moved whole ({why})"


def hold(leave: RunnerLeave, session) -> str:
    """Why `session`'s run must not be stopped yet, "" when it may be. Asks when that is not known."""
    runner, sid, now = leave.runner, str(session.pk), timezone.now()
    if not int(runner.capabilities.get("pack_check") or 0) or not runner.is_reachable:
        return ""
    c = dict((leave.checks or {}).get(sid) or {})
    if c.get("answered_at"):
        age = now - dt.datetime.fromisoformat(c["answered_at"])
        if c["ok"] and age < GOOD_FOR:
            return ""
        if not c["ok"] and age < AGAIN:
            return NOT_WHOLE.format(why=c["why"])
        c = {}
    elif c:
        if now - dt.datetime.fromisoformat(c["asked_at"]) < WAIT:
            return CHECKING
        if c["asks"] >= MAX_ASKS:
            return ""
    leave.checks = {**(leave.checks or {}), sid: {"asked_at": now.isoformat(), "asks": c.get("asks", 0) + 1}}
    runner_sync.bump(runner.pk)
    return CHECKING


def due(runner) -> list[dict]:
    """The sessions `runner` is asked about now, beside what it owes for transfers (`handoff.due_for`)."""
    checks = RunnerLeave.objects.filter(runner=runner).values_list("checks", flat=True).first() or {}
    asked = [sid for sid, c in checks.items() if not c.get("answered_at")]
    if not asked:
        return []
    return [{"id": str(b.session_id), "session_id": str(b.session_id), "session_key": b.session_key,
             "project": b.emdash_project or b.session.emdash_project or "", "check": True,
             "closed": bool(checks[str(b.session_id)].get("closed"))}
            for b in RunnerBinding.objects.filter(session_id__in=asked, runner=runner).select_related("session")
            if b.session_key]


def record(runner, session_id: str, *, ok: bool, why: str, work: bool | None = None, held: dict | None = None) -> bool:
    """The machine's answer. False when nobody is asking. `work` and `held` are for a closed session:
    whether it holds anything that is nowhere else (None: it could not tell), and what is in its
    agent's held folder."""
    from . import runner_leave  # noqa: PLC0415 — cycle: runner_leave asks through this module

    with transaction.atomic():
        leave = RunnerLeave.objects.select_for_update().filter(runner=runner).first()
        c = (leave.checks or {}).get(session_id) if leave is not None else None
        if not c or c.get("answered_at"):
            return False
        leave.checks[session_id] = {**c, "answered_at": timezone.now().isoformat(), "ok": ok,
                                    "why": "" if ok else (why or "no reason given"),
                                    **({"work": work if ok else None, "held": held or {}} if c.get("closed") else {})}
        leave.save(update_fields=["checks"])
    runner_leave.drain(runner.pk, session_ids=[session_id])
    return True
