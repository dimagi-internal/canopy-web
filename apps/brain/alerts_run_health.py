"""Alert source `learning_run_health`: a target's learning runs could not do their job of reading.

One `action` alert per target whose latest finished run could not read (`health.could_not_read`): it was served sessions
it never showed arriving, or its own turn reported that its reading was stopped (`brain_report`). A run that read what
it was served and left notes raises nothing here. WHO HAS IT:

* after one such run, the target's operator AGENT: on the brain page, and nobody is notified. What was not read is
  due again, and a debug turn is already looking at why (`health.investigate`);
* after two in a row that no agent has in hand, it is the accountable PERSON's (the target's schedule's creator, else
  the learner's accountable admin), who is told once, unless the investigation is with a person already or an open
  pull request fixes it (`_being_fixed`). Runs can start
  a second apart, so a second bad one is no sign by itself: `_in_hand` says when an agent still has it.

It is a true condition, not an event: the next run of the target that reads cleanly ends it, or, when there is nothing
left for a next run to read, the fix of what stopped this one (`_over`); a new bad run raises
it again (its fingerprint is the run). A target that has NEVER run a day after its first slot is told too
(`_never_ran`), to its operator agent only, with why no run starts; not a link judge with nothing to sort. A failed turn is told by
`harness.alerts.turn_failure`, not here. Counts, kinds and the run's own one-line reports; never a word of a session."""
from __future__ import annotations

from datetime import timedelta

from canopy_cron import next_slots

from apps.attention.alerts import DISMISS, NOTHING_OWED, Action, Raise
from apps.harness import schedule_turns
from apps.harness.models import FailureInvestigation, Turn

from . import actor as actor_mod
from . import health, registry, targets
from .models import BrainRun, BrainTarget

KIND = "learning_run_health"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)
#: How long after its first slot a target may still have no run before that is told.
FIRST_RUN_WITHIN = timedelta(days=1)
#: How long after a slot canopy's clock may still be about to fire it.
SLOT_LAG = timedelta(minutes=15)


def brain_path(workspace: str) -> str:
    return f"/w/{workspace}/brain"


def _accountable(t: BrainTarget):
    who = t.schedule.created_by if t.schedule.created_by_id else registry.accountable(t.capability)
    return who if who is not None and who.is_active else None


def _investigations(run: BrainRun) -> list[FailureInvestigation]:
    """The investigations this run's trouble with its reading was recorded on: another fault of the same run, being
    looked into, is no reason to leave this one."""
    other = {p.get("investigation") for p in run.problems or [] if p.get("kind") != "read"}
    other -= {p.get("investigation") for p in run.problems or [] if p.get("kind") == "read"}
    turns = {str(pk) for pk in Turn.objects.filter(chat_session_id=run.session_id).values_list("pk", flat=True)}
    if not turns:
        return []
    return [inv for inv in FailureInvestigation.objects.filter(last_seen__gte=run.created_at)
            .select_related("debug_turn") if turns & set(inv.turn_ids or []) and inv.pk not in other]


def _in_hand(inv: FailureInvestigation, before: BrainRun, run: BrainRun) -> bool:
    """Is a person not needed for `run`, the second bad run in a row after `before`? So when a person has `inv`
    already (told when it was handed to them), when no run has started since it was fixed, or while its debug turn is
    at work, unless it was fixed between the two runs: then the fix did not hold."""
    if inv.status in (FailureInvestigation.ESCALATED, FailureInvestigation.PENDING_DEPLOY):
        return True
    fixed = inv.resolved_at
    if fixed is not None and fixed >= run.created_at:
        return True
    if inv.status != FailureInvestigation.OPEN or inv.debug_turn is None or inv.debug_turn.finished_at is not None:
        return False
    return fixed is None or before.finished_at is None or fixed < before.finished_at


def _over(t: BrainTarget, run: BrainRun) -> bool:
    """Was all that stopped `run` fixed since, with nothing left to read? No run starts then, so none would ever come to
    show that the fix holds, and the alert would stay for good."""
    looked_into = _investigations(run)
    return (bool(looked_into)
            and all(inv.status == FailureInvestigation.RESOLVED and inv.resolved_at is not None
                    and inv.resolved_at >= run.created_at for inv in looked_into)
            and not targets.has_new(t))


def _being_fixed(run: BrainRun, row: dict) -> bool:
    """Did every session arrive, and does an open pull request fix all that `run` said stopped its reading?"""
    stopped = [p for p in run.problems or [] if p.get("kind") == "read"]
    return not row["unreceived"] and bool(stopped) and all(p.get("fix") for p in stopped)


def _waits_for_its_next_slot(t: BrainTarget, now) -> bool:
    """Is no slot of `t` owed yet, and did the latest one lose no start: nothing to read then, or refused for a reason
    that is gone? Then the next slot reads what is due now: nobody has anything to repair. A schedule that was paused, retimed or switched on again
    counts from then (`fire_after_of`), and `last_slot` is then no slot of its own: none has fired since."""
    s = t.schedule
    owed = next_slots(s.cron, s.timezone, now=schedule_turns.fire_after_of(s), count=1)
    if not owed or now >= owed[0] + SLOT_LAG:
        return False
    fired = s.last_slot is not None and next_slots(s.cron, s.timezone, now=s.last_slot - timedelta(microseconds=1),
                                                   count=1) == [s.last_slot]
    return not fired or targets.no_start_was_lost(t)


def _never_ran(t: BrainTarget, now) -> Raise | None:
    """`t`, on and with no run of any state, once its first slot is `FIRST_RUN_WITHIN` past. With nothing to read there
    is nothing to repair, so that is only shown; what its latest slot had good reason to leave waits for the next one; a refusal is
    its operator agent's work."""
    s = t.schedule
    first = next_slots(s.cron, s.timezone, now=t.created_at, count=1)
    if not first or now - first[0] < FIRST_RUN_WITHIN or BrainRun.objects.filter(target=t).exists():
        return None
    refused = targets.why_not(t, accountable=_accountable(t))
    empty = not refused and not targets.has_new(t)
    if empty and targets.has_nothing_to_judge(t):
        return None
    if not refused and not empty and _waits_for_its_next_slot(t, now):
        return None
    why = refused or ("there is nothing it may read" if empty else "nothing stops one now, and none was started")
    return Raise(
        subject_key=f"brain-target:{t.pk}",
        workspace=t.workspace_id,
        title=f"{t.capability.name} for {targets.label(t)} has never run",
        body="It has been switched on for more than a day and has learned nothing yet. Nothing is needed from you.",
        details=(f"Target {t.pk}, first due {first[0]:%Y-%m-%d %H:%M} UTC. Why no run starts: {why}. "
                 + ("Check that it is aimed at the right place and that people there let learning read their "
                    "conversations; if nobody will, take the target off." if empty else
                    "`run_learning_target` tries one now and answers with the refusal.")),
        url=brain_path(t.workspace_id),
        scopes=(f"workspace:{t.workspace_id}",),
        fingerprint=f"never-ran:{'empty' if empty else 'refused' if refused else 'not-started'}",
        handler_agent=t.operator.pk,
        work=NOTHING_OWED if empty else "",
    )


def reconcile(now) -> list[Raise]:
    out: list[Raise] = []
    aimed = list(BrainTarget.objects.filter(schedule__enabled=True)
                 .select_related("capability", "schedule__created_by", "schedule__agent", "project", "group"))
    latest = {t.pk: list(BrainRun.objects.filter(target=t).exclude(state=BrainRun.OPEN).order_by("-pk")
                         .only("pk", "target_id", "session_id", "state", "problems", "created_at", "finished_at")[:2])
              for t in aimed}
    counts = health.reads_of(r.pk for got in latest.values() for r in got)
    for t in aimed:
        rows = [health.of_run(r, counts) for r in latest[t.pk]]
        if not rows and (never := _never_ran(t, now)) is not None:
            out.append(never)
        if not rows or not health.could_not_read(rows[0]):
            continue
        run, row, name = latest[t.pk][0], rows[0], f"{t.capability.name} for {targets.label(t)}"
        if _over(t, run):
            continue
        again = len(rows) > 1 and health.could_not_read(rows[1])
        person = (_accountable(t) if again and not _being_fixed(run, row) and not any(_in_hand(inv, latest[t.pk][1], run)
                                                       for inv in _investigations(run)) else None)
        agent = t.operator
        told = health.said(row)
        details = f"Run {run.pk} {health.what(row)}." + (f" The run said: {told}." if told else "")
        if person is not None:
            body = (f"It failed twice in a row and no agent is fixing it. Ask {agent.name} to find out why, or turn "
                    f"this learning off on the Learning page. Nothing is lost.")
        else:
            body = "Nothing is needed from you. The next run tries again."
        out.append(Raise(
            subject_key=f"brain-target:{t.pk}",
            workspace=t.workspace_id,
            title=f"{name} could not read all its conversations",
            body=body,
            details=details,
            url=brain_path(t.workspace_id),
            scopes=(f"workspace:{t.workspace_id}",),
            fingerprint=f"brain-run:{run.pk}:{row['health']}",
            handler_user=getattr(person, "pk", None),
            handler_agent=None if person is not None else agent.pk,
            work=NOTHING_OWED,  # the next run reads what this one could not
            ask="",
        ))
    return out


def _target_of(alert):
    parts = alert.subject_key.split(":")
    if len(parts) != 2 or parts[0] != "brain-target" or not parts[1].isdecimal():
        return None
    return BrainTarget.objects.filter(pk=int(parts[1]), workspace_id=alert.workspace_id).first()


def actions(alert, user) -> list[Action]:
    t = _target_of(alert)
    if t is None or not getattr(user, "is_authenticated", False):
        return []
    if alert.handler_user_id != user.pk and not actor_mod.may_manage(user, t.workspace_id):
        return []
    return [DISMISS, Action("open", "Open Learning", False, href=brain_path(t.workspace_id))]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"learning_run_health has no handler for {action_id!r}")
