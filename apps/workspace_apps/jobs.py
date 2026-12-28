"""An app's JOBS: work outside canopy that a person starts from an app's page and one person approves.

A manifest's `jobs` (`manifest._validate_jobs`) names a plain job (a command from a repo's `main`,
run on a cloud machine with no model: `docs/architecture/runner-flags-and-schedules.md` § Plain
jobs), the record it works for, and what it may use while it runs. An action that carries `job`
makes the record AND asks for the approval, in one transaction. Then:

* **Nothing is unlocked by the app.** An owner of the workspace approves with a passkey
  (`jobs_kind.AppJob`), on a page canopy renders from `AppJobRun.spec`: a copy, taken when it was
  asked, of the manifest's entry, the fields the person filled in (`inputs`) and which vaults it opens
  (`vaults`). So neither a new version of the app, an edit of the record nor a vault attached later
  changes what was approved, and the job reads the approved `inputs` (`record_data`).
* **What the approval unlocks**, for the turn running THIS run and no other: the vaults of the
  project the job names that are marked `Vault.approved_jobs_only` (`vaults_for_turn`, read by
  `/credentials/resolve`), and AWS roles from `settings.CANOPY_APP_JOB_AWS_ROLES`, each bound there
  to one app and one job. canopy-web holds only the vault's ciphertext; the machine opens it.
* **It ends twice.** The roles in `aws.while_approved` stop at `access_until`; the vault and the
  roles in `aws.until_done` (which can only clean up) stay until the record says the work is over,
  at most `CLEANUP_HOURS` more, so clearing up never waits for a person.
* **`tick` is the supervisor.** While the record matches `running` and no turn is on it, the job
  is started again: a plain job has a time limit and a machine can go. The job must
  therefore be safe to start twice. One that never got as far as collecting its access is
  given up after `NEVER_OPENED`, with the reason on the record.
"""
from __future__ import annotations

import datetime as dt
import logging
import secrets

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.agents.credentials import vault_members
from apps.agents.models import Agent, AgentProject, Vault
from apps.approvals import cards
from apps.approvals import services as approvals
from apps.harness import initiator, job_repos
from apps.harness import services as harness
from apps.harness.models import Turn
from apps.harness.routing import EXECUTING
from apps.harness.session_ownership import own

from .models import LIVE, AppInstallation, AppJobRun, AppRecord, AppRecordEvent

logger = logging.getLogger(__name__)

SLUG = "app.job"
#: After the approved time, how long the clean-up roles and the vault last if the work never says it is over.
CLEANUP_HOURS = 12
#: How long an unanswered request waits.
APPROVAL_HOURS = 12
#: A turn that ended sooner than this did not get going: the next start waits longer each time.
SHORT_TURN = dt.timedelta(minutes=5)
MAX_BACKOFF_SECONDS = 600
#: How long to keep trying a job that never got as far as collecting what was unlocked.
NEVER_OPENED = dt.timedelta(minutes=20)
_SALT = "workspace_apps.job"


class JobRefused(Exception):
    """Why a run cannot be asked for, in words its person reads."""


# ---- what a run may use ------------------------------------------------------------------------

def aws_role(name: str, *, app: str, repo: str, job: str) -> dict | None:
    """The settings entry of `name` if it is bound to this app AND this job, else None."""
    entry = (getattr(settings, "CANOPY_APP_JOB_AWS_ROLES", None) or {}).get(name)
    if not entry or (entry.get("app"), entry.get("repo"), entry.get("job")) != (app, repo, job):
        return None
    return entry


def _app(inst: AppInstallation) -> str:
    return f"{inst.workspace_id}/{inst.key}"


def _vaults(workspace_id: str, handle: str, agent: Agent) -> list[Vault]:
    """The locked vaults holding something that the project `handle` gives `agent`."""
    project = AgentProject.objects.filter(workspace_id=workspace_id, handle=handle).first() if handle else None
    if project is None:
        return []
    return [v for v in _locked_vaults(agent, attachments__project=project) if v.secrets.exists()]


def _locked_vaults(agent: Agent, **where) -> list[Vault]:
    rows = (Vault.objects.filter(kind=Vault.WORKSPACE, approved_jobs_only=True, kv__gt=0, **where)
            .distinct().order_by("created_at", "pk"))
    return [v for v in rows if any(a.pk == agent.pk for a in vault_members.attached_agents(v))]


def running(turn_id, runner_id) -> AppJobRun | None:
    """The live run whose job `runner_id` is executing as `turn_id`: the turn canopy queued for it,
    still that very job. Everything an approval unlocks is asked for through here."""
    try:
        run = (AppJobRun.objects.select_related("installation", "turn__agent")
               .filter(turn_id=turn_id, turn__claimed_by=runner_id, turn__status__in=EXECUTING,
                       status=AppJobRun.LIVE, installation__enabled=True).first())
    except (ValueError, TypeError, ValidationError):  # not a turn's id
        return None
    if run is None or run.over() or not _is_its_job(run, run.turn):
        return None
    return run


def _is_its_job(run: AppJobRun, turn: Turn) -> bool:
    return (turn.job, turn.job_repo, turn.agent.slug) == (run.spec["job"], run.spec["repo"], run.spec["agent"])


def vaults_for_turn(turn_id: str, runner) -> list[Vault]:
    """The vaults an approved run opens for the machine executing its turn: those it was approved
    with that still serve its agent. Registered with `workspace_vaults.on_job_vaults`."""
    run = running(turn_id, runner.pk)
    return _locked_vaults(run.turn.agent, pk__in=run.spec["vaults"]) if run else []


def aws_for(run: AppJobRun, now=None) -> dict[str, dict]:
    """{role name: its settings entry} `run` may be given now."""
    now = now or timezone.now()
    names = list(run.spec["aws"]["until_done"])
    if run.access_until and now < run.access_until:
        names += run.spec["aws"]["while_approved"]
    app = _app(run.installation)
    out = {n: aws_role(n, app=app, repo=run.spec["repo"], job=run.spec["job"]) for n in names}
    return {n: e for n, e in out.items() if e}


# ---- asking ------------------------------------------------------------------------------------

def request(inst: AppInstallation, name: str, spec: dict, rec: AppRecord, user) -> AppJobRun:
    """Ask for `rec`'s job to run: a waiting run and its approval. In the caller's transaction."""
    agent = Agent.objects.filter(slug=spec["agent"], workspace_id=inst.workspace_id).first()
    if agent is None:
        raise JobRefused(f"this job runs as the agent '{spec['agent']}', which is not in {inst.workspace_id}")
    try:   # whose repo it is, said in full: what the approver reads, and what an AWS role is bound to
        spec = {**spec, "repo": job_repos.full_name(spec["repo"], agent)}
    except job_repos.BadJobRepo as exc:
        raise JobRefused(str(exc)) from None
    for role in [*spec["aws"]["while_approved"], *spec["aws"]["until_done"]]:
        if aws_role(role, app=_app(inst), repo=spec["repo"], job=spec["job"]) is None:
            raise JobRefused(f"canopy does not give this app's job the AWS role '{role}'")
    vaults = _vaults(inst.workspace_id, spec["vault_project"], agent)
    if spec["vault_project"] and not vaults:
        raise JobRefused(f"the project '{spec['vault_project']}' has no locked vault with anything saved in it yet")
    try:
        minutes = round(float(rec.data.get(spec["hours_field"]) or 0) * 60)
    except (TypeError, ValueError):
        minutes = 0
    if not 15 <= minutes <= spec["max_hours"] * 60:
        raise JobRefused(f"ask for between 15 minutes and {spec['max_hours']} hours")
    if AppJobRun.objects.filter(installation=inst, name=name, status__in=AppJobRun.OPEN).exists():
        raise JobRefused("one is already waiting or running; end it first")
    spec = {**spec, "vaults": [str(v.pk) for v in vaults], "inputs": _inputs(inst, name, rec)}
    try:
        with transaction.atomic():
            run = AppJobRun.objects.create(installation=inst, name=name, record=rec, spec=spec, minutes=minutes,
                                           requested_by=user)
            req, _ = approvals.create(kind=SLUG, params={"run": run.pk}, requested_by_user=user,
                                      expires_in_hours=APPROVAL_HOURS)
    except IntegrityError:
        raise JobRefused("one is already waiting or running; end it first") from None
    except approvals.ApprovalError as exc:
        raise JobRefused(str(exc)) from exc
    run.approval = req
    run.save(update_fields=["approval"])
    _write(run, rec, {spec["approval_field"]: cards.page_url(req)}, "asked for approval")
    return run


def _inputs(inst: AppInstallation, name: str, rec: AppRecord) -> dict:
    """What a person fills in to start job `name`, as `rec` holds it."""
    asked = {f for a in inst.manifest["actions"].values() if a.get("job") == name for f in a.get("input") or []}
    return {f: rec.data.get(f) for f in sorted(asked)}


def record_data(run: AppJobRun) -> dict:
    """The record as the job reads it: what was approved wins over a later edit."""
    return {**run.record.data, **run.spec["inputs"]}


def _write(run: AppJobRun, rec: AppRecord | None, values: dict, action: str) -> None:
    """What canopy itself writes on the record, in its history as canopy's."""
    changes = {k: [rec.data.get(k), v] for k, v in values.items() if rec.data.get(k) != v} if rec else {}
    if not changes:
        return
    rec.data = {**rec.data, **values}
    rec.save(update_fields=["data", "updated_at"])
    AppRecordEvent.objects.create(installation=run.installation, space=rec.space, record=rec, record_ref=rec.pk,
                                  collection=rec.collection, action=action, op="update", changes=changes,
                                  actor_label="canopy")


# ---- a run's life ------------------------------------------------------------------------------

def _locked(pk: int) -> tuple[AppJobRun | None, AppRecord | None]:
    """The run and its record, the record locked first (as `services.act` does)."""
    row = AppJobRun.objects.filter(pk=pk).values("record_id").first()
    if row is None:
        return None, None
    rec = AppRecord.objects.select_for_update().filter(pk=row["record_id"] or 0).first()
    run = (AppJobRun.objects.select_for_update(of=("self",)).select_related("installation__workspace", "turn")
           .filter(pk=pk).first())
    return run, rec


def wanted(run: AppJobRun, rec: AppRecord | None) -> bool:
    """Whether the record still says this work is on."""
    from .services import _matches  # noqa: PLC0415 — services calls this module

    return rec is not None and _matches(rec.data, run.spec["running"])


def approve(run_id: int, approval_id: int, user) -> AppJobRun:
    """The approval's effect (`jobs_kind.AppJob.execute`): the clock starts and the job is queued."""
    run, rec = _locked(run_id)
    if run is None or run.approval_id != approval_id or run.status != AppJobRun.WAITING:
        raise JobRefused("this request is no longer waiting for approval")
    if not run.installation.enabled:
        raise JobRefused("the app is switched off")
    if not wanted(run, rec):
        raise JobRefused("it was cancelled in the app")
    if any(rec.data.get(f) != v for f, v in run.spec["inputs"].items()):
        raise JobRefused("it was changed in the app after this was asked; cancel it there and start it again")
    now = timezone.now()
    run.status, run.approved_by, run.approved_at = AppJobRun.LIVE, user, now
    run.access_until = now + dt.timedelta(minutes=run.minutes)
    run.hard_end = run.access_until + dt.timedelta(hours=CLEANUP_HOURS)
    run.save(update_fields=["status", "approved_by", "approved_at", "access_until", "hard_end"])
    _write(run, rec, run.spec["approved"], "approved")
    _start(run)
    return run


def closed(run_id: int) -> None:
    """The approval closed without a yes: declined, withdrawn or expired."""
    run, rec = _locked(run_id)
    if run is None or run.status != AppJobRun.WAITING:
        return
    _end(run, AppJobRun.CLOSED, "not approved")
    if wanted(run, rec):
        _write(run, rec, run.spec["declined"], "not approved")


def _end(run: AppJobRun, status: str, note: str) -> None:
    run.status, run.ended_at, run.note = status, timezone.now(), note[:300]
    run.save(update_fields=["status", "ended_at", "note"])


def _start(run: AppJobRun) -> None:
    agent = Agent.objects.filter(slug=run.spec["agent"], workspace_id=run.installation.workspace_id).first()
    if agent is None:
        run.note = f"the agent {run.spec['agent']} is gone"
        run.save(update_fields=["note"])
        return
    run.starts += 1
    # The key is random: one a caller could guess would let them queue a turn of their own under it first,
    # and be handed what this run unlocks.
    turn, made = harness.enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_API, prompt="",
        idempotency_key=f"app-job:{run.pk}:{run.starts}:{secrets.token_urlsafe(16)}",
        origin_ref={"app_job": run.pk, "app": _app(run.installation), "schedule_name": run.installation.name},
        routing=Turn.CLOUD_ONLY, job=run.spec["job"], job_repo=run.spec["repo"],
        initiator=initiator.system(via=f"app-job:{run.pk}", accountable=run.approved_by),
        ownership=own(agent))
    if not made or not _is_its_job(run, turn):
        raise RuntimeError(f"app job run {run.pk}: the queue answered with a turn that is not its own")
    run.turn, run.next_start_at, run.note = turn, None, ""
    run.save(update_fields=["starts", "turn", "next_start_at", "note"])


def step(run_id: int, now=None) -> None:
    """Move one open run on: end it, or start its job again."""
    now = now or timezone.now()
    with transaction.atomic():
        run, rec = _locked(run_id)
        if run is None or run.status not in AppJobRun.OPEN:
            return
        if run.status == AppJobRun.WAITING:
            if not wanted(run, rec) or not run.installation.enabled:
                _end(run, AppJobRun.CLOSED, "cancelled in the app")
                if run.approval_id:   # after this commits: a decision locks the request, then the record
                    transaction.on_commit(lambda pk=run.approval_id: approvals.supersede(
                        pk, None, why="Cancelled in the app."))
            return
        if not wanted(run, rec):
            _end(run, AppJobRun.ENDED, "")
            return
        if run.over(now):
            _end(run, AppJobRun.ENDED, "it never said it was finished")
            _write(run, rec, run.spec["lost"], "gave up")
            return
        if not run.installation.enabled:
            return  # switched off: nothing new starts; the clean-up time still runs out
        turn = run.turn
        if turn is not None and turn.status in Turn.NON_TERMINAL:
            return
        if run.next_start_at is None:
            began = getattr(turn, "claimed_at", None)
            ended = getattr(turn, "finished_at", None) or now
            short = began is None or ended - began < SHORT_TURN
            run.short_ends = run.short_ends + 1 if short else 0
            wait = min(15 * 2 ** min(run.short_ends, 8), MAX_BACKOFF_SECONDS) if short else 0
            run.next_start_at = now + dt.timedelta(seconds=wait)
            run.save(update_fields=["short_ends", "next_start_at"])
            if run.opened_at is None and turn is not None:
                # Nothing it could leave behind was ever unlocked, so giving up needs no clean-up.
                why, said = run.note or turn.result_note or "The job could not start.", run.spec.get("note_field")
                note = {said: why[:300]} if said else {}
                if now - run.approved_at > NEVER_OPENED:
                    _end(run, AppJobRun.ENDED, why)
                    _write(run, rec, {**run.spec["lost"], **note}, "gave up")
                    return
                _write(run, rec, note, "could not start")
        if now >= run.next_start_at:
            _start(run)


def tick() -> None:
    for pk in AppJobRun.objects.filter(status__in=AppJobRun.OPEN).values_list("pk", flat=True):
        try:
            step(pk)
        except Exception:  # noqa: BLE001 — one stuck run must not hold up the others
            logger.exception("app job run %s: step failed", pk)


def record_changed(rec: AppRecord) -> None:
    """An action changed `rec`: a run it ends closes now, so what it unlocked locks at once."""
    if rec.space != LIVE:
        return
    pks = list(AppJobRun.objects.filter(record=rec, status__in=AppJobRun.OPEN).values_list("pk", flat=True))
    for pk in pks:
        run = AppJobRun.objects.get(pk=pk)
        if not wanted(run, rec):
            step(pk)


# ---- the job's own way back to its record ------------------------------------------------------

def token(run: AppJobRun) -> str:
    """What the job shows canopy to read and act on its ONE record; dies with the turn and the run."""
    return signing.dumps({"r": run.pk, "t": str(run.turn_id)}, salt=_SALT)


def by_token(raw: str) -> AppJobRun | None:
    try:
        said = signing.loads(raw or "", salt=_SALT, max_age=dt.timedelta(days=2))
    except signing.BadSignature:
        return None
    run = (AppJobRun.objects.select_related("installation", "record", "turn")
           .filter(pk=said.get("r"), turn_id=said.get("t"), turn__status__in=EXECUTING, status=AppJobRun.LIVE,
                   installation__enabled=True, record__isnull=False).first())
    return None if run is None or run.over() else run
