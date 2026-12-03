"""Alert source `learning_run_health`: a target's latest learning run could not do its job of reading.

One `action` alert per target whose latest finished run is `blind`, `partial` or `troubled` (`health.verdict`): it was
served sessions it never showed arriving, or its own turn reported what stopped it (`brain_report`). Held by the
target's accountable person (its schedule's creator, else the learner's accountable admin), on the brain page. It is a
true condition, not an event: the next run of the target that reads cleanly ends it, and a new bad run raises it again
(its fingerprint is the run). A failed turn is told by `harness.alerts.turn_failure`, not here. Counts, kinds and the
run's own one-line reports; never a word of a session."""
from __future__ import annotations

from apps.attention.alerts import DISMISS, Action, Raise

from . import actor as actor_mod
from . import health, registry, targets
from .models import BrainRun, BrainTarget

KIND = "learning_run_health"
SEVERITY = "action"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)


def brain_path(workspace: str) -> str:
    return f"/w/{workspace}/brain"


def _accountable(t: BrainTarget):
    who = t.schedule.created_by if t.schedule.created_by_id else registry.accountable(t.capability)
    return who if who is not None and who.is_active else None


def _what(row: dict) -> str:
    if row["health"] == health.BLIND:
        return f"read none of the {row['served']} sessions it was served"
    if row["health"] == health.PARTIAL:
        return f"could not read {row['unreceived']} of the {row['served']} sessions it was served"
    return "reported a problem with its own reading"


def reconcile(now) -> list[Raise]:
    out: list[Raise] = []
    aimed = list(BrainTarget.objects.filter(schedule__enabled=True)
                 .select_related("capability", "schedule__created_by", "project", "group"))
    latest = {}
    for t in aimed:
        run = (BrainRun.objects.filter(target=t).exclude(state=BrainRun.OPEN).order_by("-pk")
               .only("pk", "target_id", "state", "problems", "created_at", "finished_at").first())
        if run is not None:
            latest[t.pk] = run
    counts = health.reads_of(r.pk for r in latest.values())
    for t in aimed:
        run = latest.get(t.pk)
        if run is None:
            continue
        row = health.of_run(run, counts)
        if row["health"] not in health.UNHEALTHY:
            continue
        who = _accountable(t)
        said = "; ".join(f"{p['kind']}: {p['detail']}" for p in row["problems"])[:600]
        out.append(Raise(
            subject_key=f"brain-target:{t.pk}",
            workspace=t.workspace_id,
            title=f"{t.capability.name} for {targets.label(t)}: run {run.pk} {_what(row)}",
            body=("What it could not read does not count as learned, so the next run reads it again. "
                  + (f"The run said: {said}. " if said else "")
                  + "If it keeps happening, the reading itself needs fixing: see the run on the brain page."),
            url=brain_path(t.workspace_id),
            scopes=(f"workspace:{t.workspace_id}",),
            fingerprint=f"brain-run:{run.pk}:{row['health']}",
            handler_user=getattr(who, "pk", None),
            ask="A learning run you answer for could not read what it was served.",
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
