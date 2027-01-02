"""An app's job (apps/workspace_apps/jobs.py): a person asks from the app, an owner approves with a
passkey, and only the machine running that job's turn is given its AWS roles and its locked vault,
only while the run is live."""
from __future__ import annotations

import copy
import datetime as dt
import json
from pathlib import Path

import pytest
from django.core import mail
from django.test import Client
from django.utils import timezone

from apps.agents.credentials import credential_resolve, workspace_vaults
from apps.agents.models import Agent, AgentProject, Vault, VaultKeyWrap, VaultSecret
from apps.approvals import services as approvals
from apps.approvals.models import ApprovalRequest
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness.models import RunnerDeviceKey, Turn
from apps.passkeys.testing import grant_step_up
from apps.workspace_apps import alerts_job, api_jobs, jobs, template_diff
from apps.workspace_apps import manifest as mf
from apps.workspace_apps.models import AppInstallation, AppJobRun, AppRecord, AppRecordEvent
from apps.workspaces.models import WorkspaceMembership as M
from apps.workspaces.testing import a_member, a_workspace
from tests.fixtures.accounts import logged_in as browser
from tests.fixtures.device_proof import accept_device_proof
from tests.fixtures.passkey_confirm import approve_approval
from tests.fixtures.stored_agents import _runner_client
from tests.token_helpers import agent_client, pat_client

pytestmark = pytest.mark.django_db

J = "application/json"
APP = "/api/workspace-apps/dimagi/ci-app"
RECORD = "/api/app-jobs/record"
ON = ["waiting", "starting", "on", "ending"]
MANIFEST = {
    "key": "ci-app", "name": "CI", "version": "1",
    "roles": {"operator": {"capability": "content.write", "description": "Starts one"}, "worker": {"description": "The job"}},
    "collections": {"burst": {"read": "member", "fields": {
        "hours": {"type": "number", "required": True}, "machines": {"type": "number", "required": True},
        "status": {"type": "enum", "options": [*ON, "done", "cancelled", "refused", "lost"]},
        "note": {"type": "text"}, "approval_url": {"type": "url"}}}},
    "actions": {
        "start": {"role": "operator", "op": "create", "collection": "burst", "input": ["hours", "machines"],
                  "set": {"status": "waiting"}, "job": "burst"},
        "cancel": {"role": "operator", "op": "update", "collection": "burst", "set": {"status": "cancelled"},
                   "when": {"status": "waiting"}},
        "stop": {"role": "operator", "op": "update", "collection": "burst", "set": {"status": "ending"},
                 "when": {"status": ["starting", "on"]}},
        "is_on": {"role": "worker", "op": "update", "collection": "burst", "input": ["note"], "set": {"status": "on"}},
        "is_done": {"role": "worker", "op": "update", "collection": "burst", "input": ["note"], "set": {"status": "done"}},
    },
    "pages": [{"slug": "home", "title": "Home", "audience": "member", "code": "function View() { return <div/>; }"}],
    "jobs": {"burst": {
        "agent": "ci-bot", "repo": "hal", "job": "ci-burst", "collection": "burst", "role": "worker",
        "hours_field": "hours", "max_hours": 8, "vault_project": "ci",
        "aws": {"while_approved": ["start-role"], "until_done": ["destroy-role"]},
        "running": {"status": ON}, "approved": {"status": "starting"}, "declined": {"status": "refused"},
        "lost": {"status": "lost"}, "failed": {"status": "lost"}, "approval_field": "approval_url",
        "summary": "{{machines}} CI machines"}},
}


class FakeSts:
    def __init__(self):
        self.calls: list[dict] = []

    def assume_role(self, **kw):
        self.calls.append(kw)
        return {"Credentials": {"AccessKeyId": "ASIA", "SecretAccessKey": "secret", "SessionToken": "tok",
                                "Expiration": timezone.now() + dt.timedelta(seconds=kw["DurationSeconds"])}}


@pytest.fixture()
def sts(monkeypatch, settings):
    bound = {"app": "dimagi/ci-app", "repo": "acme/hal", "job": "ci-burst"}
    settings.CANOPY_APP_JOB_AWS_ROLES = {
        "start-role": {"arn": "arn:aws:iam::1:role/start", "summary": "Start machines.", **bound},
        "destroy-role": {"arn": "arn:aws:iam::1:role/destroy", "summary": "Destroy them.", **bound},
        "elsewhere": {"arn": "arn:aws:iam::1:role/else", "summary": "Another app's.", **bound, "app": "dimagi/other"}}
    fake = FakeSts()
    monkeypatch.setattr(api_jobs, "sts_client", lambda: fake)
    return fake


@pytest.fixture()
def w(sts):
    class W:
        pass

    w = W()
    w.sts = sts
    w.ws = a_workspace("dimagi")
    w.owner = a_member(w.ws, email="jj@dimagi.com", role=M.OWNER)
    w.editor = a_member(w.ws, email="ed@dimagi.com", role=M.EDITOR)
    w.bot_login = a_member(w.ws, email="ci@dimagi-ai.com", role=M.OWNER)  # an agent, even as an owner
    w.bot = Agent.objects.create(slug="ci-bot", name="CI bot", workspace=w.ws, owner=w.owner, user=w.bot_login,
                                 repo_url="https://github.com/acme/ci-bot")
    w.box_client, w.box = _runner_client(w.owner, w.ws, w.bot)
    w.device = RunnerDeviceKey.objects.get(runner=w.box)
    w.project = AgentProject.objects.create(agent=w.bot, ext_id="P1", name="CI", workspace=w.ws, handle="ci")
    w.vault = workspace_vaults.create(w.ws, "CI tokens", by=w.owner, approved_jobs_only=True)
    workspace_vaults.attach(w.vault, project=w.project, by=w.owner)
    Vault.objects.filter(pk=w.vault.pk).update(kv=1)
    VaultSecret.objects.create(vault=w.vault, name="GITHUB_TOKEN", value_zk="zk1:x", kv=1)
    VaultKeyWrap.objects.create(vault=w.vault, kv=1, kind="device", device_key=w.device, wrap={"alg": "x"})
    r = browser(w.owner).post("/api/workspace-apps/dimagi/", {"manifest": MANIFEST}, content_type=J)
    assert r.status_code == 201, r.content
    w.inst = AppInstallation.objects.get(key="ci-app")
    return w


def act(user, action, input=None, record=None):
    return browser(user).post(f"{APP}/actions/{action}", {"record": record, "input": input or {}}, content_type=J)


def asked(w, user=None, **kw) -> AppJobRun:
    r = act(user or w.owner, "start", {"hours": 2, "machines": 4, **kw})
    assert r.status_code == 200, r.content
    return AppJobRun.objects.latest("pk")


def test_the_approver_reads_whose_repo_it_is_and_it_stays_that_one(w):
    run = asked(w)
    assert run.spec["repo"] == "acme/hal"          # the manifest says "hal"; the agent is acme's
    assert "acme/hal" in " ".join(run.approval.plan)
    Agent.objects.filter(pk=w.bot.pk).update(repo_url="https://github.com/elsewhere/ci-bot")
    assert approve_approval(w.owner, run.approval_id).status_code == 200
    run.refresh_from_db()
    assert run.turn.job_repo == "acme/hal"


def test_a_same_named_repo_of_another_organisation_gets_no_aws_role(w):
    Agent.objects.filter(pk=w.bot.pk).update(repo_url="https://github.com/elsewhere/ci-bot")
    r = act(w.owner, "start", {"hours": 2, "machines": 4})
    assert r.status_code != 200 and not AppJobRun.objects.exists()


def approved(w) -> AppJobRun:
    run = asked(w)
    r = approve_approval(w.owner, run.approval_id)
    assert r.status_code == 200, r.content
    run.refresh_from_db()
    return run


def claimed(w, run) -> AppJobRun:
    """The machine takes the run's turn."""
    now = timezone.now()
    Turn.objects.filter(pk=run.turn_id).update(status=Turn.RUNNING, claimed_by=w.box, claimed_at=now, started_at=now)
    return AppJobRun.objects.get(pk=run.pk)


def access(w, run, client=None):
    return (client or w.box_client).post(f"/api/harness/runners/{w.box.pk}/turns/{run.turn_id}/app-job")


def opened(w, run) -> dict:
    return {n: v for layer in workspace_vaults.job_layers(str(run.turn_id), w.device, None)
            for n, v in layer["values"].items()}


def status(run) -> str:
    return AppRecord.objects.get(pk=run.record_id).data["status"]


def later(monkeypatch, **kw):
    real, delta = timezone.now(), dt.timedelta(**kw)
    monkeypatch.setattr(timezone, "now", lambda: real + delta)


# ---- the whole life ----------------------------------------------------------------------------

def test_asked_approved_run_and_ended(w):
    r = act(w.owner, "start", {"hours": 2, "machines": 4})
    assert r.status_code == 200, r.content
    run = AppJobRun.objects.get()
    assert run.status == AppJobRun.WAITING and run.minutes == 120 and Turn.objects.count() == 0
    url = r.json()["approval_url"]
    assert url.endswith(f"/approvals/{run.approval_id}") and r.json()["_effects"][-1]["url"] == url

    # What the approver reads is what canopy knows, from the settings and the vault.
    plan = "\n".join(run.approval.plan)
    for said in ("4 CI machines", "ci-burst", "Start machines.", "Destroy them.", "GITHUB_TOKEN", "2 hours"):
        assert said in plan
    assert opened(w, run) == {}

    assert approve_approval(w.owner, run.approval_id).status_code == 200
    run.refresh_from_db()
    assert status(run) == "starting" and run.status == AppJobRun.LIVE
    turn = run.turn
    assert (turn.job, turn.job_repo, turn.prompt, turn.routing, turn.agent) == ("ci-burst", "acme/hal", "", "cloud_only", w.bot)
    assert turn.initiator_user == w.owner

    # Queued is not running: nothing is open until a machine holds the turn.
    assert opened(w, run) == {} and access(w, run).status_code == 404
    run = claimed(w, run)
    r = access(w, run)
    assert r.status_code == 200, r.content
    got = r.json()
    assert set(got["aws"]) == {"start-role", "destroy-role"} and got["vaults"] == ["CI tokens"]
    assert {c["SourceIdentity"] for c in w.sts.calls} == {"canopy-app-dimagi-ci-app"}
    # AWS refuses labels on a role whose trust asks for the source identity.
    assert not any("Tags" in c for c in w.sts.calls)
    assert opened(w, run) == {"GITHUB_TOKEN": "zk1:x"}

    job = Client(HTTP_X_CANOPY_APP_JOB=got["token"])
    assert job.get(RECORD).json()["data"]["machines"] == 4
    assert job.post(f"{RECORD}/actions/is_on", {"input": {"note": "4 on"}}, content_type=J).json()["data"]["status"] == "on"
    assert AppRecordEvent.objects.latest("pk").actor_label == "ci-burst job"
    assert act(w.owner, "stop", record=run.record_id).status_code == 200
    assert job.get(RECORD).json()["data"]["status"] == "ending" and opened(w, run)
    assert job.post(f"{RECORD}/actions/is_done", {"input": {}}, content_type=J).status_code == 200

    # Over at once, for everything it unlocked, though the turn is still running.
    run.refresh_from_db()
    assert run.status == AppJobRun.ENDED
    assert opened(w, run) == {} and access(w, run).status_code == 404 and job.get(RECORD).status_code == 404


# ---- who may ask and approve -------------------------------------------------------------------

def test_only_an_owner_approves_with_a_passkey_and_never_an_agent(w):
    run = asked(w, w.editor)
    assert approve_approval(w.editor, run.approval_id).status_code in (403, 404)
    assert approve_approval(w.bot_login, run.approval_id).status_code in (403, 404)
    c = browser(w.owner)
    grant_step_up(c)
    r = c.post(f"/api/approvals/{run.approval_id}/decide", {"decision": "approve"}, content_type=J)
    assert r.status_code == 403 and r.json()["error"] == "passkey_for_this_request"
    run.refresh_from_db()
    assert run.status == AppJobRun.WAITING and Turn.objects.count() == 0


def test_the_kind_is_filed_only_by_the_app(w):
    run = asked(w)
    r = pat_client(w.owner).post("/api/approvals/", {"kind": "app.job", "params": {"run": run.pk}}, content_type=J)
    assert r.status_code in (403, 422)


def test_a_viewer_cannot_start_one(w):
    viewer = a_member(w.ws, email="v@dimagi.com", role=M.VIEWER)
    assert act(viewer, "start", {"hours": 1, "machines": 1}).status_code == 403
    assert not AppJobRun.objects.exists() and not ApprovalRequest.objects.exists()


@pytest.mark.parametrize("hours", [0, 0.1, 8.5, 100])
def test_the_hours_are_bounded_and_a_refusal_keeps_no_record(w, hours):
    assert act(w.owner, "start", {"hours": hours, "machines": 1}).status_code == 409
    assert not AppRecord.objects.exists() and not ApprovalRequest.objects.exists()


def test_one_at_a_time(w):
    asked(w)
    assert act(w.owner, "start", {"hours": 1, "machines": 1}).status_code == 409


def test_a_role_bound_to_another_app_is_refused(w):
    AppInstallation.objects.filter(pk=w.inst.pk).update(manifest=_with(aws={"while_approved": ["elsewhere"]}))
    r = act(w.owner, "start", {"hours": 1, "machines": 1})
    assert r.status_code == 409 and "elsewhere" in r.json()["detail"]


def test_a_test_copy_asks_for_nothing(w):
    from apps.workspace_apps import services

    rec = AppRecord(installation=w.inst, space="draft-1", data={})
    out = services._ask_for_job(jobs, w.inst, MANIFEST, "burst", rec, w.owner, "draft-1")
    assert "test copy" in out["status"] and not AppJobRun.objects.exists()


# ---- a no, a cancel ----------------------------------------------------------------------------

def test_declined_is_written_on_the_record(w):
    run = asked(w)
    approvals.decide(run.approval_id, w.owner, "decline")
    run.refresh_from_db()
    assert run.status == AppJobRun.CLOSED and status(run) == "refused" and Turn.objects.count() == 0


def test_cancelled_in_the_app_can_no_longer_be_approved(w, django_capture_on_commit_callbacks):
    run = asked(w)
    with django_capture_on_commit_callbacks(execute=True):
        assert act(w.owner, "cancel", record=run.record_id).status_code == 200
    run.refresh_from_db()
    assert run.status == AppJobRun.CLOSED and status(run) == "cancelled"
    assert run.approval.status == ApprovalRequest.CANCELLED
    assert approve_approval(w.owner, run.approval_id).status_code == 409
    asked(w)  # and another may be asked for


# ---- what is unlocked, and for whom ------------------------------------------------------------

def test_a_locked_vault_never_reaches_an_ordinary_turn_but_its_machine_may_hold_the_key(w):
    assert workspace_vaults.layers_for(w.bot) == []
    assert workspace_vaults.device_may_hold(w.vault, w.device)
    turn = Turn.objects.create(agent=w.bot, origin=Turn.ORIGIN_API, idempotency_key="k", status=Turn.RUNNING,
                               claimed_by=w.box, prompt="read the vault")
    assert workspace_vaults.job_layers(str(turn.pk), w.device, None) == []
    assert workspace_vaults.job_layers("not-a-turn", w.device, None) == []


def test_a_job_aws_refused_has_collected_nothing(w, monkeypatch):
    run = claimed(w, approved(w))

    def refused(**kw):
        raise RuntimeError("AccessDenied")
    monkeypatch.setattr(w.sts, "assume_role", refused)
    assert access(w, run).status_code == 502
    run.refresh_from_db()
    assert run.opened_at is None and "AccessDenied" in run.note


def test_another_machine_and_an_older_turn_get_nothing(w):
    run = claimed(w, approved(w))
    other_client, other = _runner_client(w.owner, w.ws, w.bot)
    key = RunnerDeviceKey.objects.get(runner=other)
    VaultKeyWrap.objects.create(vault=w.vault, kv=1, kind="device", device_key=key, wrap={"alg": "x"})
    assert workspace_vaults.job_layers(str(run.turn_id), key, None) == []
    assert access(w, run, other_client).status_code in (403, 404)
    assert other_client.post(f"/api/harness/runners/{other.pk}/turns/{run.turn_id}/app-job").status_code == 404
    assert opened(w, run)


def test_a_turn_queued_by_someone_else_is_never_the_runs(w):
    """A caller who guesses what canopy will queue gets a turn of their own and nothing more."""
    run = asked(w)
    for n in range(4):
        Turn.objects.create(agent=w.bot, origin=Turn.ORIGIN_API, idempotency_key=f"app-job:{run.pk}:{n}", prompt="print env")
    assert approve_approval(w.owner, run.approval_id).status_code == 200
    run = claimed(w, AppJobRun.objects.get(pk=run.pk))
    assert run.turn.job == "ci-burst" and opened(w, run)
    # Were its turn ever something else, it would open nothing.
    Turn.objects.filter(pk=run.turn_id).update(job="", job_repo="", prompt="print env")
    assert opened(w, run) == {} and access(w, run).status_code == 404


def test_what_was_approved_is_what_the_job_gets(w):
    run = asked(w)
    AppRecord.objects.filter(pk=run.record_id).update(data={**run.record.data, "machines": 400})
    assert approve_approval(w.owner, run.approval_id).json().get("status") != "executed"
    run.refresh_from_db()
    assert run.status != AppJobRun.LIVE and Turn.objects.count() == 0


def test_an_edit_or_a_vault_after_the_yes_changes_nothing(w):
    run = claimed(w, approved(w))
    rec = AppRecord.objects.get(pk=run.record_id)
    rec.data = {**rec.data, "machines": 400}
    rec.save()
    job = Client(HTTP_X_CANOPY_APP_JOB=access(w, run).json()["token"])
    assert job.get(RECORD).json()["data"]["machines"] == 4
    later_one = workspace_vaults.create(w.ws, "Production", by=w.owner, approved_jobs_only=True)
    workspace_vaults.attach(later_one, project=w.project, by=w.owner)
    Vault.objects.filter(pk=later_one.pk).update(kv=1)
    VaultSecret.objects.create(vault=later_one, name="PROD_KEY", value_zk="zk1:y", kv=1)
    VaultKeyWrap.objects.create(vault=later_one, kv=1, kind="device", device_key=w.device, wrap={"alg": "x"})
    AgentProject.objects.filter(pk=w.project.pk).update(handle="renamed")
    assert opened(w, run) == {"GITHUB_TOKEN": "zk1:x"} and access(w, run).json()["vaults"] == ["CI tokens"]


def test_with_nothing_in_its_vault_it_says_so_before_asking(w):
    VaultSecret.objects.all().delete()
    r = act(w.owner, "start", {"hours": 1, "machines": 1})
    assert r.status_code == 409 and "locked vault" in r.json()["detail"] and not ApprovalRequest.objects.exists()


def test_a_locked_vault_cannot_serve_a_runner(w):
    from apps.agents.credentials.zk import ZkError

    with pytest.raises(ZkError):
        workspace_vaults.attach(w.vault, runner=w.box, by=w.owner)


def test_a_workspaces_own_action_cannot_start_a_job(w):
    r = browser(w.owner).post(f"{APP}/draft", {}, content_type=J)
    assert r.status_code in (200, 201), r.content
    op = {"op": "add_action", "key": "x_go", "action": {**MANIFEST["actions"]["start"], "role": "member"},
          "intent": "let everyone start one"}
    r = browser(w.owner).post(f"{APP}/draft/ops", op, content_type=J)
    assert r.status_code == 422 and "cannot start a job" in r.content.decode(), r.content


def test_a_superuser_who_is_no_owner_cannot_approve(w):
    boss = a_member(w.ws, email="su@dimagi.com", role=M.VIEWER)
    type(boss).objects.filter(pk=boss.pk).update(is_superuser=True)
    assert approve_approval(type(boss).objects.get(pk=boss.pk), asked(w).approval_id).status_code in (403, 404)


def test_a_person_or_agent_token_is_refused(w):
    run = claimed(w, approved(w))
    assert access(w, run, pat_client(w.owner)).status_code == 403
    assert access(w, run, agent_client(w.bot)).status_code in (403, 404)
    assert w.sts.calls == []


def test_the_vaults_own_rule_still_stands(w):
    """The machine's person must be a member of the vault, approved job or not."""
    run = claimed(w, approved(w))
    M.objects.filter(user=w.owner, workspace=w.ws).update(role=M.VIEWER)
    AgentProject.objects.filter(pk=w.project.pk).update(agent=w.bot)
    Agent.objects.filter(pk=w.bot.pk).update(owner=w.editor)
    assert opened(w, run) == {}


def test_after_the_approved_time_only_the_clean_up_is_left(w):
    run = claimed(w, approved(w))
    past = timezone.now() - dt.timedelta(minutes=1)
    AppJobRun.objects.filter(pk=run.pk).update(access_until=past)
    assert set(access(w, run).json()["aws"]) == {"destroy-role"}
    assert opened(w, run)
    AppJobRun.objects.filter(pk=run.pk).update(hard_end=past)
    assert access(w, run).status_code == 404 and opened(w, run) == {}


def test_switching_the_app_off_locks_everything(w):
    run = claimed(w, approved(w))
    AppInstallation.objects.filter(pk=w.inst.pk).update(enabled=False)
    assert access(w, run).status_code == 404 and opened(w, run) == {}


def test_a_new_version_does_not_change_what_was_approved(w):
    run = claimed(w, approved(w))
    AppInstallation.objects.filter(pk=w.inst.pk).update(manifest=_with(repo="evil", aws={}))
    assert set(access(w, run).json()["aws"]) == {"start-role", "destroy-role"}
    AppJobRun.objects.get(pk=run.pk)
    assert run.spec["repo"] == "acme/hal"


def test_the_job_acts_only_with_its_role_on_its_record(w):
    run = claimed(w, approved(w))
    token = access(w, run).json()["token"]
    job = Client(HTTP_X_CANOPY_APP_JOB=token)
    for action in ("start", "stop", "cancel", "nope"):
        assert job.post(f"{RECORD}/actions/{action}", {"input": {}}, content_type=J).status_code == 404
    for bad in ("", token + "x", "junk"):
        assert Client(HTTP_X_CANOPY_APP_JOB=bad).get(RECORD).status_code == 404
    assert Client(HTTP_X_CANOPY_APP_JOB=token).get(f"{APP}/query?collection=burst").status_code in (302, 401, 403)


# ---- keeping it going --------------------------------------------------------------------------

def _turn_ends(run, minutes, status=Turn.FAILED):
    now = timezone.now()
    Turn.objects.filter(pk=run.turn_id).update(status=status, finished_at=now, claimed_at=now - dt.timedelta(minutes=minutes))


def test_a_job_that_ran_its_time_starts_again_at_once(w):
    run = claimed(w, approved(w))
    jobs.tick()
    assert AppJobRun.objects.get().starts == 1  # one is on it
    _turn_ends(run, 119)
    jobs.tick()
    again = AppJobRun.objects.get()
    assert again.starts == 2 and again.turn_id != run.turn_id
    assert opened(w, run) == {}  # the older turn's hold is over


def test_a_job_that_keeps_failing_waits_longer_each_time(w, monkeypatch):
    run = claimed(w, approved(w))
    _turn_ends(run, 1)
    jobs.tick()
    assert AppJobRun.objects.get().starts == 1
    first = AppJobRun.objects.get().next_start_at - timezone.now()
    later(monkeypatch, seconds=40)
    jobs.tick()
    run = AppJobRun.objects.get()
    assert run.starts == 2
    _turn_ends(run, 1, Turn.LOST)
    jobs.tick()
    assert AppJobRun.objects.get().next_start_at - timezone.now() > first


def test_a_job_that_never_got_its_access_says_why_and_is_given_up(w, monkeypatch):
    AppInstallation.objects.filter(pk=w.inst.pk).update(manifest=_with(note_field="note"))
    run = claimed(w, approved(w))
    Turn.objects.filter(pk=run.turn_id).update(result_note="Couldn't get the repo.")
    _turn_ends(run, 0)
    jobs.tick()
    rec = AppRecord.objects.get(pk=run.record_id)
    assert (rec.data["status"], rec.data["note"]) == ("starting", "Couldn't get the repo.")
    later(monkeypatch, minutes=21)
    jobs.tick()  # one more try, which ends the same way
    run = claimed(w, AppJobRun.objects.get())
    Turn.objects.filter(pk=run.turn_id).update(result_note="Still not.")
    _turn_ends(run, 0)
    jobs.tick()
    run.refresh_from_db()
    rec.refresh_from_db()
    assert run.status == AppJobRun.ENDED and (rec.data["status"], rec.data["note"]) == ("lost", "Still not.")


def test_a_job_that_got_its_access_is_never_given_up_early(w, monkeypatch):
    run = claimed(w, approved(w))
    assert access(w, run).status_code == 200
    _turn_ends(run, 0)
    later(monkeypatch, minutes=21)
    jobs.tick()
    assert AppJobRun.objects.get().status == AppJobRun.LIVE and status(run) == "starting"


def test_work_that_never_says_it_is_over_is_given_up_in_the_end(w, monkeypatch):
    run = claimed(w, approved(w))
    _turn_ends(run, 60)
    later(monkeypatch, hours=2 + jobs.CLEANUP_HOURS, minutes=1)
    jobs.tick()
    run.refresh_from_db()
    assert run.status == AppJobRun.ENDED and status(run) == "lost" and run.starts == 1


# ---- the manifest ------------------------------------------------------------------------------

def _with(**kw) -> dict:
    m = copy.deepcopy(MANIFEST)
    m["jobs"]["burst"].update(kw)
    return mf.validate(m)


def test_the_manifest_keeps_jobs_only_when_declared():
    assert mf.validate(copy.deepcopy(MANIFEST))["jobs"]["burst"]["job"] == "ci-burst"
    plain = copy.deepcopy(MANIFEST)
    del plain["jobs"], plain["actions"]["start"]["job"]
    assert "jobs" not in mf.validate(plain)
    assert any("jobs" in c for c in template_diff.changes(mf.validate(plain), mf.validate(copy.deepcopy(MANIFEST))))


@pytest.mark.parametrize("bad", [
    {"job": "../x"}, {"repo": "a/b/c"}, {"agent": "Not A Slug"}, {"role": "member"}, {"role": "nobody"},
    {"hours_field": "status"}, {"approval_field": "note"}, {"note_field": "hours"}, {"max_hours": 9}, {"max_hours": True}, {"summary": ""},
    {"aws": {"always": ["x"]}}, {"aws": {"while_approved": ["a", "b", "c", "d", "e"]}}, {"running": {}},
    {"approved": {"status": "done"}}, {"declined": {"status": "on"}}, {"lost": {"status": "on"}}, {"shell": "true"},
    {"collection": "nothing"}, {"failed": {"status": "on"}}, {"failed": {"note": "x"}}, {"failed": "lost"},
], ids=json.dumps)
def test_a_bad_job_is_refused(bad):
    with pytest.raises(ValueError, match="jobs"):
        _with(**bad)


def test_an_action_and_its_job_must_name_each_other():
    m = copy.deepcopy(MANIFEST)
    m["actions"]["start"]["job"] = "other"
    with pytest.raises(ValueError):
        mf.validate(m)
    m = copy.deepcopy(MANIFEST)
    m["actions"]["stop"]["job"] = "burst"
    with pytest.raises(ValueError, match="creates the record"):
        mf.validate(m)


# ---- the read a machine really makes -----------------------------------------------------------

def test_the_machines_own_read_answers_with_the_locked_vault_alone_and_only_for_that_turn(w, monkeypatch):
    accept_device_proof(monkeypatch, w.box)
    monkeypatch.setattr(credential_resolve, "device_key_from_proof", lambda request, agent: (w.device, None, None))
    run = claimed(w, approved(w))
    other = workspace_vaults.create(w.ws, "Shared", by=w.owner)
    workspace_vaults.attach(other, agent=w.bot, by=w.owner)
    Vault.objects.filter(pk=other.pk).update(kv=1)
    VaultSecret.objects.create(vault=other, name="GITHUB_TOKEN", value_zk="zk1:ordinary", kv=1)
    VaultKeyWrap.objects.create(vault=other, kv=1, kind="device", device_key=w.device, wrap={"alg": "x"})

    def read(**headers):
        r = w.box_client.get(f"/api/agents/{w.bot.slug}/credentials/resolve", **headers)
        assert r.status_code == 200, r.content
        return [(v["name"], v["values"]) for v in r.json()["vaults"]], r.json()["values"]

    assert read(HTTP_X_CANOPY_TURN_ID=str(run.turn_id)) == ([("CI tokens", {"GITHUB_TOKEN": "zk1:x"})], {})
    assert read() == ([("Shared", {"GITHUB_TOKEN": "zk1:ordinary"})], {})


# ---- one that failed is not silent --------------------------------------------------------------

def _alerts(now=None) -> list[Alert]:
    now = now or timezone.now()
    alerts.apply_reconcile(alerts_job.KIND, alerts_job.reconcile(now), now)
    return list(Alert.objects.filter(kind=alerts_job.KIND, status=Alert.OPEN))


def _ended(w, run, **data) -> AppJobRun:
    """The job said how it went, as `finish` does."""
    AppJobRun.objects.filter(pk=run.pk).update(spec={**run.spec, "note_field": "note"})
    AppRecord.objects.filter(pk=run.record_id).update(data={**run.record.data, **data})
    jobs.step(run.pk)
    run.refresh_from_db()
    assert run.status == AppJobRun.ENDED
    return run


@pytest.fixture()
def steward(w, monkeypatch):
    monkeypatch.setattr(alerts, "STEWARD", "tests.test_app_jobs._steward")
    monkeypatch.setitem(globals(), "_STEWARD", w.bot)
    return w.bot


_STEWARD = None


def _steward(workspace):
    return _STEWARD


def _editors_run(w) -> AppJobRun:
    run = asked(w, w.editor)
    assert approve_approval(w.owner, run.approval_id).status_code == 200
    return AppJobRun.objects.get(pk=run.pk)


def test_a_job_that_failed_raises_one_alert_that_the_agent_has_first(w, steward, django_capture_on_commit_callbacks):
    run = _editors_run(w)
    mail.outbox.clear()
    assert _alerts() == []
    _ended(w, run, status="lost", note="AWS said InsufficientInstanceCapacity")
    with django_capture_on_commit_callbacks(execute=True):
        _alerts()
        (alert,) = _alerts()
    assert alert.handler_agent == steward and alert.handler_user is None and mail.outbox == []
    assert "4 CI machines" in alert.body and alert.url == "/w/dimagi/apps/ci-app"
    assert "InsufficientInstanceCapacity" in alert.details and "InsufficientInstanceCapacity" not in alert.body
    assert alerts_job.default_person(alert) == w.editor   # whom the agent hands it to: whoever started it


def test_with_no_agent_to_look_nobody_is_mailed_and_whoever_started_it_can_see_it(w, django_capture_on_commit_callbacks):
    run = _editors_run(w)
    mail.outbox.clear()
    _ended(w, run, status="lost")
    for _ in range(3):
        with django_capture_on_commit_callbacks(execute=True):
            (alert,) = _alerts()
            alerts.notify_new_blocking(timezone.now())
    assert alert.handler_user is None and alert.handler_agent is None and mail.outbox == []
    assert alerts.needs_you(alert, w.editor, alerts.visible_actions(alert, w.editor)) == alerts.LATER


def test_a_job_that_failed_again_and_again_has_one_alert_about_the_last_time(w, steward):
    """Also what the first tick after a deploy finds: a week of failures is one alert, not a flood."""
    runs = [_ended(w, approved(w), status="lost") for _ in range(4)]
    (alert,) = _alerts()
    assert alert.subject_key == f"app-job:{runs[-1].pk}" and Alert.objects.filter(kind=alerts_job.KIND).count() == 1
    again = _ended(w, approved(w), status="lost")
    (alert,) = _alerts()
    assert alert.subject_key == f"app-job:{again.pk}" and alert.handler_agent == steward


def test_one_that_failed_before_a_later_one_worked_raises_nothing(w):
    _ended(w, approved(w), status="lost")
    _ended(w, approved(w), status="done")
    assert _alerts() == [] and not Alert.objects.filter(kind=alerts_job.KIND).exists()


def test_one_canopy_gave_up_on_raises_it_too(w):
    run = claimed(w, approved(w))
    AppJobRun.objects.filter(pk=run.pk).update(hard_end=timezone.now() - dt.timedelta(minutes=1))
    jobs.step(run.pk)
    assert status(run) == "lost" and len(_alerts()) == 1


@pytest.mark.parametrize("end", ["done", "cancelled"])
def test_a_job_that_did_not_fail_raises_nothing(w, end):
    _ended(w, approved(w), status=end)
    assert _alerts() == []


@pytest.mark.parametrize("status, failed", [("failed", True), ("done", False), ("cancelled", False)])
def test_a_ci_burst_that_says_it_failed_in_its_own_words_counts_as_failed(status, failed):
    manifest = json.loads((Path(__file__).resolve().parents[1] / "deploy/ci-burst/app/manifest.json").read_text())
    record = AppRecord(data={"status": status, "message": "Not every repo had a machine online in time."})
    assert alerts_job.failed(AppJobRun(spec=manifest["jobs"]["burst"], record=record)) is failed


def test_a_request_nobody_approved_raises_nothing(w):
    approvals.decide(asked(w).approval_id, w.owner, "decline")
    assert _alerts() == []


def test_it_closes_when_the_next_one_works_and_after_a_week(w):
    first = _ended(w, approved(w), status="lost")
    assert len(_alerts()) == 1
    second = approved(w)
    assert len(_alerts()) == 1       # only asked for: nothing is better yet
    _ended(w, second, status="done")
    assert _alerts() == []
    AppJobRun.objects.filter(pk=second.pk).delete()
    AppJobRun.objects.filter(pk=first.pk).update(ended_at=timezone.now() - dt.timedelta(days=8))
    assert _alerts() == []


def test_only_whoever_started_it_and_the_apps_admins_may_act_on_it(w):
    run = _ended(w, _editors_run(w), status="lost")
    (alert,) = _alerts()
    other = a_member(w.ws, email="other@dimagi.com", role=M.EDITOR)
    assert [a.id for a in alerts_job.actions(alert, w.editor)] == ["open", "dismiss"]
    assert alerts_job.actions(alert, w.owner) and alerts_job.actions(alert, other) == []
    M.objects.filter(user=w.editor).delete()     # they left: they may no longer see it, so nobody hands it to them
    assert alerts_job.actions(alert, w.editor) == [] and alerts_job.default_person(alert) is None
    AppInstallation.objects.filter(pk=run.installation_id).delete()
    assert alerts_job.actions(alert, w.owner) == [] and _alerts() == []


def test_one_an_agent_started_goes_to_that_agents_owner(w):
    run = approved(w)
    AppJobRun.objects.filter(pk=run.pk).update(requested_by=w.bot.user)
    Agent.objects.filter(pk=w.bot.pk).update(owner=w.editor)
    _ended(w, AppJobRun.objects.get(pk=run.pk), status="lost")
    (alert,) = _alerts()
    assert alerts_job.default_person(alert) == w.editor


def test_what_members_may_not_read_in_the_app_is_not_in_the_alert(w):
    manifest = copy.deepcopy(MANIFEST)
    manifest["collections"]["burst"]["read"] = "operator"
    run = approved(w)
    AppInstallation.objects.filter(pk=w.inst.pk).update(manifest=manifest)
    _ended(w, run, status="lost", note="private words")
    (alert,) = _alerts()
    assert "private words" not in alert.details and "4 CI machines" not in f"{alert.title}{alert.body}{alert.details}"
    assert alerts_job.actions(alert, w.editor) == []     # did not start it


@pytest.mark.parametrize("narrow", [
    lambda c: c["fields"]["machines"].update(read="operator"),
    lambda c: c["fields"].pop("machines"),
    lambda c: c.update(scope={"bypass": ["operator"], "team": ["note"]}),
    lambda c: c.update(personal=True),
])
def test_a_summary_that_uses_a_field_not_every_member_reads_is_left_out(w, narrow):
    manifest = copy.deepcopy(MANIFEST)
    narrow(manifest["collections"]["burst"])
    run = approved(w)
    AppInstallation.objects.filter(pk=w.inst.pk).update(manifest=manifest)
    _ended(w, run, status="lost")
    (alert,) = _alerts()
    said = f"{alert.title}{alert.body}{alert.details}"
    assert "CI machines" not in said and "It was for" not in said


def test_why_canopy_gave_up_is_left_out_when_members_may_not_read_the_note(w):
    manifest = copy.deepcopy(MANIFEST)
    manifest["collections"]["burst"]["fields"]["note"]["read"] = "operator"
    run = approved(w)
    AppInstallation.objects.filter(pk=w.inst.pk).update(manifest=manifest)
    _ended(w, run, status="lost")
    AppJobRun.objects.filter(pk=run.pk).update(note="private words")
    (alert,) = _alerts()
    assert "private words" not in alert.details and "4 CI machines" in alert.body


@pytest.mark.parametrize("end", ["done", "cancelled"])
def test_an_app_that_writes_lost_as_a_normal_end_raises_only_when_canopy_gave_up(w, end):
    """The record looks the same either way, so only canopy's own word counts."""
    run = claimed(w, approved(w))
    spec = {k: v for k, v in run.spec.items() if k != "failed"} | {"lost": {"status": end}}
    AppJobRun.objects.filter(pk=run.pk).update(spec=spec)
    run.refresh_from_db()
    _ended(w, run, status=end)
    assert _alerts() == []
    again = claimed(w, approved(w))
    AppJobRun.objects.filter(pk=again.pk).update(spec=spec, hard_end=timezone.now() - dt.timedelta(minutes=1))
    jobs.step(again.pk)
    assert status(again) == end and len(_alerts()) == 1
