"""Alert source `learning_run_health`: a target's learning runs could not do their job of reading.

One `action` alert per target whose latest finished run could not read (`health.could_not_read`): it was served sessions
it never showed arriving, or its own turn reported that its reading was stopped (`brain_report`). A run that read what it
was served and left notes raises nothing here. WHO HAS IT:

* after one such run, the target's operator AGENT: on the brain page, and nobody is notified. What was not read is
  due again, and a debug turn is already looking at why (`health.investigate`);
* after two in a row it is not healing, and it is the accountable PERSON's (the target's schedule's creator, else the
  learner's accountable admin), who is told once, unless the investigation is with a person already.

It is a true condition, not an event: the next run of the target that reads cleanly ends it, and a new bad run raises
it again (its fingerprint is the run). A failed turn is told by `harness.alerts.turn_failure`, not here. Counts, kinds
and the run's own one-line reports; never a word of a session."""
from __future__ import annotations

from apps.attention.alerts import DISMISS, NOTHING_OWED, Action, Raise
from apps.harness.models import FailureInvestigation, Turn

from . import actor as actor_mod
from . import health, registry, targets
from .models import BrainRun, BrainTarget

KIND = "learning_run_health"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)


def brain_path(workspace: str) -> str:
    return f"/w/{workspace}/brain"


def _accountable(t: BrainTarget):
    who = t.schedule.created_by if t.schedule.created_by_id else registry.accountable(t.capability)
    return who if who is not None and who.is_active else None


def _with_a_person(run: BrainRun) -> bool:
    """Is the investigation this run's trouble opened with a person, who was told when it was handed to them?"""
    turns = {str(pk) for pk in Turn.objects.filter(chat_session_id=run.session_id).values_list("pk", flat=True)}
    return bool(turns) and any(turns & set(ids or []) for ids in FailureInvestigation.objects.filter(
        status=FailureInvestigation.ESCALATED).values_list("turn_ids", flat=True))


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
        if not rows or not health.could_not_read(rows[0]):
            continue
        run, row, name = latest[t.pk][0], rows[0], f"{t.capability.name} for {targets.label(t)}"
        again = len(rows) > 1 and health.could_not_read(rows[1])
        person = _accountable(t) if again and not _with_a_person(run) else None
        agent = t.operator
        told = health.said(row)
        told = f" The run said: {told}." if told else ""
        if person is not None:
            body = (f"Two runs in a row had trouble, so this is not fixing itself. Ask {agent.name} to find out why "
                    f"and fix it, or turn this learning off on the brain page. Nothing is lost: what was not read is "
                    f"read by the next run that can.{told}")
        else:
            body = f"Nothing is needed from a person. What it could not read is read again by the next run.{told}"
        out.append(Raise(
            subject_key=f"brain-target:{t.pk}",
            workspace=t.workspace_id,
            title=f"{name}: run {run.pk} {health.what(row)}",
            body=body,
            url=brain_path(t.workspace_id),
            scopes=(f"workspace:{t.workspace_id}",),
            fingerprint=f"brain-run:{run.pk}:{row['health']}",
            handler_user=getattr(person, "pk", None),
            handler_agent=None if person is not None else agent.pk,
            work=NOTHING_OWED,  # the next run reads what this one could not
            ask=f"{name} has failed to read its sessions twice in a row." if person is not None else "",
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
    return [DISMISS, Action("open", "Open the brain page", False, href=brain_path(t.workspace_id))]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"learning_run_health has no handler for {action_id!r}")
