"""Alert source `app_job_failed`: an approved job an app ran ended without doing its work.

A failed turn alerts the people on its schedule, and an app's job has no schedule, so nobody heard. A run FAILED when
canopy gave it up, or when its record looks as the manifest's `failed` says. Without a `failed`, what the job itself
wrote raises nothing: `lost` may be the app's word for a normal end too, and the two cannot be told apart. Only a job's newest run counts, so a job has at most one alert, however often it failed (and
the first tick after a deploy raises no backlog). It goes when a later run ends, which then speaks for itself, or
after `STANDS`.

The workspace's steward agent has it first (most are a token, an AWS limit or a fault it can look into) and hands it
to whoever STARTED the job (an agent's owner, when an agent did). With no steward nobody is mailed: the alert is on the
screens of those who may act on it. Those are whoever started it and the app's admins, and what the record says is in it
only where every member may read every field it comes from.
"""
from __future__ import annotations

import datetime as dt

from apps.agents.models import Agent
from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces.links import scoped_path

from . import access, services
from .models import AppJobRun

KIND = "app_job_failed"
SEVERITY = "action"
HANDLER = "agent"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)

STANDS = dt.timedelta(days=7)


def failed(run: AppJobRun) -> bool:
    """Did canopy give it up (only then does an ended run carry a note), or did the job say that it failed?"""
    if run.record is None:
        return False
    said = run.spec.get("failed")
    return bool(run.note or (said and services._matches(run.record.data, said)))


def _for_every_member(spec: dict) -> set[str]:
    """The fields of a collection that every member reads on every record."""
    if not spec or spec.get("personal") or spec.get("scope") or not services.may_read(spec, {"member"}):
        return set()
    return set(services.readable(spec, {"member"}))


def _started_by(run: AppJobRun):
    """The person who started it (an agent's owner, when an agent did), while they may still open the app."""
    user = run.requested_by
    agent = Agent.objects.filter(user=user).select_related("owner").first() if user is not None else None
    user = agent.owner if agent is not None else user
    return user if user is not None and user.is_active and access.may_open(user, run.installation) else None


def _raise(run: AppJobRun) -> Raise:
    inst, data = run.installation, run.record.data
    shown = _for_every_member(inst.manifest["collections"].get(run.record.collection) or {})
    summary, note = run.spec["summary"], run.spec.get("note_field")
    what = services.fill(summary, data) if services.placeholders(summary) <= shown else ""
    said = str(data.get(note) or "") if note in shown else ""
    why = run.note if not note or note in shown else ""   # canopy writes the same words in the note field
    return Raise(
        subject_key=f"app-job:{run.pk}", workspace=inst.workspace_id,
        title=f"Work started from {inst.name} did not finish as it should"[:300],
        body=(f"It was for: {what}. " if what else "") + "It has ended, and the app shows how it went. "
             "If it is still needed, put right what stopped it and start it again there.",
        details="\n".join(filter(None, [
            f"App {inst.workspace_id}/{inst.key}, job {run.spec['job']} of {run.spec['repo']}, run {run.pk}, "
            f"started {run.starts} times, last turn {run.turn_id}.",
            f"Started by {run.requested_by.email}." if run.requested_by else "",
            f"The app's record says: {said}" if said else "", f"canopy noted: {why}" if why else ""])),
        url=scoped_path(inst.workspace_id, f"/apps/{inst.key}"), scopes=(f"workspace:{inst.workspace_id}",),
        fingerprint=str(run.pk),
        ask=f"Work started from {inst.name} did not finish. Start it again if it is still needed.")


def reconcile(now) -> list[Raise]:
    """The newest ended run of each job, where it failed."""
    runs = (AppJobRun.objects.filter(status=AppJobRun.ENDED, approved_at__isnull=False, ended_at__gte=now - STANDS,
                                     installation__enabled=True)
            .select_related("installation", "record", "requested_by").order_by("-ended_at", "-pk"))
    newest: dict[tuple, AppJobRun] = {}
    for run in runs:
        newest.setdefault((run.installation_id, run.name), run)
    return [_raise(run) for run in newest.values() if failed(run)]


def _run_of(alert) -> AppJobRun | None:
    pk = alert.subject_key.partition(":")[2]
    return (AppJobRun.objects.select_related("installation", "requested_by").filter(pk=pk).first()
            if pk.isdecimal() else None)


def default_person(alert):
    run = _run_of(alert)
    return _started_by(run) if run is not None else None


def actions(alert, user) -> list[Action]:
    run = _run_of(alert)
    if run is None or not getattr(user, "is_authenticated", False):
        return []
    starter = _started_by(run)
    if (starter is None or starter.pk != user.pk) and not access.may_manage(user, run.installation.workspace_id):
        return []
    return [Action("open", "See how it went", closes=False, href=alert.url), DISMISS]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
