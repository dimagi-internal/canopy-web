"""The two routes a running app job uses (`jobs.py`).

`POST /api/harness/runners/{rid}/turns/{tid}/app-job`: the machine running the job's turn collects what
the approval unlocked (AWS keys, and a token for the job's one record). The vault's ciphertext is
not here: the machine reads that with its device proof (`/credentials/resolve`).

`/api/app-jobs/record`: the job itself, which holds no canopy login, reads that record and runs the
actions its manifest gives its role.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid
from typing import Any

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import HttpError

from apps.agents.api_aws import MIN_SESSION_SECONDS, SESSION_SECONDS, sts_client
from apps.agents.aws_sealed import sts_name
from apps.agents.holding import runner_may_hold_agent
from apps.api.auth import session_auth
from apps.api.errors import ProblemError
from apps.api.route_gates import gate
from apps.events import services as events

from . import jobs, services
from .models import LIVE, AppJobRun

logger = logging.getLogger(__name__)

runner_router = Router(auth=session_auth, tags=["workspace-apps"])
job_router = Router(tags=["workspace-apps"])


class AppJobAccessOut(Schema):
    record_url: str
    token: str
    #: The locked vaults, by name, that the machine opens for this job with its device proof.
    vaults: list[str]
    access_until: str
    #: {role name: {AccessKeyId, SecretAccessKey, SessionToken, Expiration}}.
    aws: dict[str, dict[str, str]]


class AppJobRecordOut(Schema):
    id: int
    data: dict[str, Any]
    access_until: str


class AppJobActIn(Schema):
    input: dict[str, Any] = {}


def _keys(run: AppJobRun, name: str, entry: dict, seconds: int) -> dict[str, str]:
    app = f"{run.installation.workspace_id}-{run.installation.key}"
    try:
        out = sts_client().assume_role(
            RoleArn=entry["arn"], RoleSessionName=sts_name(f"canopy-app-{app}-{run.pk}"), DurationSeconds=seconds,
            # No session tags: a role whose trust requires this source identity refuses them, since AWS
            # checks sts:TagSession without that key. The session's name already says the app and run.
            SourceIdentity=sts_name(f"canopy-app-{app}"))
    except Exception as exc:  # noqa: BLE001 — botocore's errors; the message is safe to show
        logger.warning("app job %s: assume_role %s failed: %s", run.pk, entry["arn"], exc)
        # The machine only learns the status code, so the reason is kept here for the app's record.
        AppJobRun.objects.filter(pk=run.pk).update(note=f"AWS refused the role {name}: {exc}"[:300])
        raise ProblemError(502, "AWS refused the role", detail=f"{name}: {str(exc)[:300]}") from exc
    creds = out["Credentials"]
    ends = creds["Expiration"]
    if isinstance(ends, dt.datetime):
        ends = ends.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {**{k: creds[k] for k in ("AccessKeyId", "SecretAccessKey", "SessionToken")}, "Expiration": str(ends)}


@runner_router.post("/{runner_id}/turns/{turn_id}/app-job", response=AppJobAccessOut,
                    summary="What an approved app job may use, for the machine running it")
# only the box's own runner token (a PAT is 403), turn claimed by it and executing
@gate("runner", "runner-holds-agent", kind="runner-protocol", step_up="runner protocol")
def turn_app_job(request: HttpRequest, runner_id: uuid.UUID, turn_id: uuid.UUID) -> AppJobAccessOut:
    """AWS keys and a record token for the ONE app job turn this runner is executing, only while
    the run a person approved is live. A role given for the approved time is left out once that
    time is up. Only with this runner's own runner token. 404 for any other turn."""
    rtok = getattr(request, "runner_token", None)
    if rtok is None:
        raise ProblemError(403, "A runner token is required",
                           detail="only a runner, signed in with its device key, may ask for a job's access")
    run = jobs.running(turn_id, rtok.runner_id) if str(rtok.runner_id) == str(runner_id) else None
    if run is None or not runner_may_hold_agent(rtok.runner, run.turn.agent):
        raise HttpError(404, "turn not found")
    now, aws = timezone.now(), {}
    for name, entry in jobs.aws_for(run, now).items():
        until = run.hard_end if name in run.spec["aws"]["until_done"] else run.access_until
        # STS's shortest session is 15 minutes: the last keys of a role may outlast it by less than that.
        left = max(MIN_SESSION_SECONDS, int((until - now).total_seconds()))
        aws[name] = _keys(run, name, entry, min(SESSION_SECONDS, left))
    # Only now: a job AWS refused has collected nothing, so `jobs.step` may say so and give it up.
    AppJobRun.objects.filter(pk=run.pk, opened_at=None).update(opened_at=now)
    events.record(
        [{"source": "workspace_apps.jobs", "kind": "app.job.access", "level": "info", "key": f"app-job:{run.pk}",
          "summary": f"{run.installation.name}: access for its approved job on {rtok.runner.name}",
          "payload": {"run": run.pk, "turn": str(turn_id), "runner": str(rtok.runner_id), "aws_roles": sorted(aws)}}],
        workspace=run.installation.workspace)
    base = getattr(settings, "CANOPY_PUBLIC_BASE_URL", "").rstrip("/")
    return AppJobAccessOut(record_url=f"{base}/api/app-jobs/record", token=jobs.token(run),
                           vaults=[v.name for v in jobs.vaults_for_turn(str(turn_id), rtok.runner)],
                           access_until=run.access_until.isoformat(), aws=aws)


def _run(request: HttpRequest) -> AppJobRun:
    run = jobs.by_token(request.META.get("HTTP_X_CANOPY_APP_JOB", ""))
    if run is None:
        raise HttpError(404, "not found")
    return run


def _record_out(run: AppJobRun) -> AppJobRecordOut:
    run.record.refresh_from_db()
    return AppJobRecordOut(id=run.record_id, data=jobs.record_data(run), access_until=run.access_until.isoformat())


@job_router.get("/app-jobs/record", response=AppJobRecordOut, auth=None, summary="The record a running app job works for")
@gate("signed-link")
def get_app_job_record(request: HttpRequest) -> AppJobRecordOut:
    """With the run's token in `X-Canopy-App-Job`. 404 once the run or its turn is over."""
    return _record_out(_run(request))


@job_router.post("/app-jobs/record/actions/{action}", response=AppJobRecordOut, auth=None,
                 summary="A running app job acts on its one record")
@gate("signed-link", kind="content")
def act_app_job_record(request: HttpRequest, action: str, payload: AppJobActIn) -> AppJobRecordOut:
    """Only an update the app's manifest gives the job's role, on its own record."""
    run = _run(request)
    spec = run.installation.manifest["actions"].get(action)
    if spec is None or spec["role"] != run.spec["role"] or spec["op"] != "update" \
            or spec["collection"] != run.record.collection:
        raise HttpError(404, f"no action '{action}'")
    try:
        services.act(run.installation, roles={run.spec["role"]}, action=action, record_id=run.record_id,
                     input=payload.input, user=None, space=LIVE, label=f"{run.spec['job']} job")
    except services.Refused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    return _record_out(run)
