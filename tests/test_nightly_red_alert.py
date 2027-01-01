"""A scheduled check on main that keeps failing reaches the agent that keeps canopy running."""
from __future__ import annotations

from datetime import timedelta

import pytest
import requests
import yaml
from django.core import mail
from django.core.cache import cache
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import alert_work
from apps.harness.alerts import nightly_red as src
from apps.harness.models import RepairAgent, Turn
from apps.products.models import Product
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests._source import ROOT
from tests.fixtures.repair_agent import looks_into_failures

NIGHTLY = "nightly-walks.yml"
WEEKLY = "contract-nightly.yml"
#: conftest.py replaces it in every test.
REAL_GET = src._raw_get


@pytest.fixture
def github(monkeypatch):
    """What GitHub answers: `runs[workflow]` is its conclusions, newest first; None is GitHub not answering."""
    state = {"runs": {}, "asked": 0}

    class _Answer:
        def __init__(self, workflow):
            self.workflow = workflow

        def raise_for_status(self):
            pass

        def json(self):
            return {"workflow_runs": [
                {"name": f"The {self.workflow} checks", "conclusion": c, "html_url": f"https://github.com/run/{i}"}
                for i, c in enumerate(state["runs"].get(self.workflow, ["success"] * 3))]}

    def get(workflow):
        state["asked"] += 1
        if state["runs"] is None:
            raise requests.ConnectionError("no route")
        return _Answer(workflow)

    monkeypatch.setattr(src, "_raw_get", get)
    monkeypatch.setattr(alerts, "SOURCES", ["apps.harness.alerts.nightly_red"])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: pytest.fail("nobody is told"))
    return state


@pytest.fixture
def keeper(db, django_user_model, settings):
    """The fleet's debugger, whose own login is a member of its workspace."""
    owner = django_user_model.objects.create_user(username="o", email="o@dimagi.com", password="x")
    own = django_user_model.objects.create_user(username="fixer", email="fixer@dimagi-ai.com", password="x")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=own, role=WorkspaceMembership.EDITOR)
    Product.objects.create(slug="canopy", name="canopy", workspace=ws, built_in=True)
    return looks_into_failures(Agent.objects.create(slug="fixer", name="Fixer", email=own.email, workspace=ws, owner=owner, user=own))


def _later(**ago):
    """The tick that comes `ago` later, once GitHub is due to be asked again."""
    cache.clear()
    now = timezone.now() + timedelta(**ago)
    alerts.tick(now)
    return now


def test_three_red_nights_start_the_agents_work_and_tell_no_person(github, keeper):
    github["runs"][NIGHTLY] = ["failure", "failure", "success"]
    _later()
    assert not Alert.objects.exists()                       # two nights is not yet a pattern

    github["runs"][NIGHTLY] = ["timed_out", "failure", "failure"]
    _later()
    a = Alert.objects.get()
    assert a.handler_agent == keeper and a.handler_user is None and a.workspace_id == "dimagi"
    assert a.title == "The nightly-walks.yml checks: its last 3 scheduled runs failed"
    assert NIGHTLY in a.details and "https://github.com/run/0" in a.details

    _later(hours=3)
    turn = Turn.objects.get()
    assert turn.agent == keeper and turn.initiator_via == alert_work.VIA and f"alert {a.pk}" in turn.prompt
    assert mail.outbox == []

    github["runs"][NIGHTLY] = ["success", "timed_out", "failure"]
    _later(hours=4)
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED


def test_a_weekly_check_reaches_the_agent_at_its_first_red_run(github, keeper):
    github["runs"][WEEKLY] = ["failure", "success", "success"]
    _later()
    a = Alert.objects.get()
    assert a.handler_agent == keeper and a.title == "The contract-nightly.yml checks: its last run failed"

    github["runs"][WEEKLY] = ["success", "failure", "failure"]
    _later(hours=4)
    a.refresh_from_db()
    assert a.status == Alert.RESOLVED


def test_a_run_started_by_hand_counts_only_for_a_weekly_check(monkeypatch):
    """A fix to a weekly check, proved by hand on main, closes the alert that day."""
    asked = []
    monkeypatch.setattr(src.requests, "get", lambda url, params, timeout: asked.append(params))
    REAL_GET(WEEKLY)
    REAL_GET(NIGHTLY)
    weekly, nightly = asked
    assert "event" not in weekly and nightly["event"] == "schedule"
    assert weekly["branch"] == nightly["branch"] == "main"


@pytest.mark.guard
def test_the_weekly_checks_are_the_ones_whose_schedule_is_weekly():
    """`WEEKLY` names a check on a weekly schedule; one put back to nightly leaves it."""
    for workflow in src.WEEKLY:
        on = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())[True]
        assert all(s["cron"].split()[4] != "*" for s in on["schedule"]), workflow


def test_the_repos_beside_it_are_watched_with_no_list_of_their_workflows(github, keeper, monkeypatch):
    """Three red runs, or one of a workflow too seldom to have three; a green one in between is not a pattern."""
    def run(file, conclusion):
        return {"path": f".github/workflows/{file}", "conclusion": conclusion, "name": file.partition(".")[0],
                "html_url": f"https://github.com/run/{file}"}

    answers = {"dimagi-internal/ace-web": [run("drift.yml", "failure")] * 3 + [run("fine.yml", "success")] * 3,
               "dimagi-internal/connect-labs": [run("weekly.yml", "failure"), run("weekly.yml", "success"),
                                                run("often.yml", "failure"), run("often.yml", "success"),
                                                run("often.yml", "failure")]}

    class _Runs:
        def __init__(self, repo):
            self.repo = repo

        def raise_for_status(self):
            pass

        def json(self):
            return {"workflow_runs": answers.get(self.repo, [])}

    monkeypatch.setattr(src, "_raw_recent", _Runs)
    _later()
    drift, weekly = Alert.objects.order_by("subject_key")
    assert drift.subject_key == "nightly_red:ace-web/drift.yml" and weekly.subject_key == "nightly_red:connect-labs/weekly.yml"
    assert drift.title == "drift: its last 3 scheduled runs failed" and weekly.title == "weekly: its last run failed"
    assert "dimagi-internal/ace-web, .github/workflows/drift.yml" in drift.details
    assert src.actions(drift, keeper.user)[0].href == "https://github.com/dimagi-internal/ace-web/actions/workflows/drift.yml"

    answers.clear()
    _later(hours=4)
    assert not Alert.objects.filter(status=Alert.OPEN).exists()


def test_a_workflow_with_fewer_runs_than_that_is_left_alone(github, keeper):
    github["runs"][NIGHTLY] = ["failure", "failure"]
    assert src.reconcile(timezone.now()) == []


def test_the_agent_and_the_admins_can_open_or_dismiss_it_and_others_cannot(github, keeper, django_user_model):
    github["runs"][NIGHTLY] = ["failure"] * 3
    _later()
    a = Alert.objects.get()
    plain_member = django_user_model.objects.create_user(username="m", email="m@dimagi.com", password="x")
    WorkspaceMembership.objects.create(workspace_id="dimagi", user=plain_member, role=WorkspaceMembership.EDITOR)
    for who, offered in ((keeper.user, ["open", "dismiss"]), (keeper.owner, ["open", "dismiss"]), (plain_member, [])):
        assert [x.id for x in src.actions(a, who)] == offered


def test_github_not_answering_closes_nothing_and_is_not_asked_every_minute(github, keeper):
    github["runs"][NIGHTLY] = ["failure"] * 3
    _later()
    github["runs"] = None
    _later()
    assert Alert.objects.get().status == Alert.OPEN
    asked = github["asked"]
    alerts.tick(timezone.now())
    assert github["asked"] == asked


def test_with_nobody_to_give_it_to_github_is_not_asked(github, keeper):
    RepairAgent.objects.all().delete()
    assert src.reconcile(timezone.now()) == [] and github["asked"] == 0


@pytest.mark.guard
def test_every_scheduled_workflow_is_watched():
    scheduled = {f.name for f in (ROOT / ".github/workflows").glob("*.yml")
                 # YAML reads the key `on` as true.
                 if "schedule" in (yaml.safe_load(f.read_text()).get(True) or {})}
    assert set(src.WORKFLOWS) == scheduled, "a workflow with a `schedule:` belongs in nightly_red.WORKFLOWS"
