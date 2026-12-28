"""Every job saved before a repo said its owner keeps the repo it reached (delete once deployed)."""
from importlib import import_module

import pytest
from django.apps import apps as live

from apps.agents.models import Agent
from apps.harness.models import AgentSchedule, Turn
from apps.workspaces.testing import a_member, a_workspace

pytestmark = pytest.mark.django_db


def _run(app, name):
    import_module(f"apps.{app}.migrations.{name}").say_the_owner(live, None)


def test_saved_jobs_keep_their_repo():
    ws = a_workspace("w1")
    user = a_member(ws, email="jj@example.org")
    # The agent's own organisation is another one: its saved job must not move there.
    agent = Agent.objects.create(slug="bot", name="Bot", workspace=ws, owner=user,
                                 repo_url="https://github.com/acme/bot")

    def schedule(name, **kw):
        return AgentSchedule.objects.create(agent=agent, name=name, cron="0 9 * * *", created_by=user, **kw)

    job = {"job": "sync", "routing": Turn.CLOUD_ONLY}
    rows = {"tools": schedule("a", job_repo="tools", **job), "other/tools": schedule("b", job_repo="other/tools", **job),
            "": schedule("c", prompt="/bot:turn")}

    def turn(key, repo, status):
        return Turn.objects.create(agent=agent, workspace=ws, origin=Turn.ORIGIN_CANOPY_SCHEDULER, idempotency_key=key,
                                   job="sync", job_repo=repo, routing=Turn.CLOUD_ONLY, status=status)

    waiting, over, draft = (turn("1", "tools", Turn.QUEUED), turn("2", "tools", Turn.DONE),
                            turn("3", "canopy:41", Turn.QUEUED))
    _run("harness", "0192_job_repo_says_its_owner")
    for was, row in rows.items():
        row.refresh_from_db()
        assert row.job_repo == ("dimagi-internal/tools" if was == "tools" else was)
    for row in (waiting, over, draft):
        row.refresh_from_db()
    assert [waiting.job_repo, over.job_repo, draft.job_repo] == ["dimagi-internal/tools", "tools", "canopy:41"]


def test_an_installed_apps_job_keeps_its_repo():
    from apps.workspace_apps.models import AppTemplate, AppTemplateVersion

    template = AppTemplate.objects.create(key="x/ci", name="CI")
    old = AppTemplateVersion.objects.create(template=template, version="1", manifest={"jobs": {"b": {"repo": "tools"}}})
    none = AppTemplateVersion.objects.create(template=template, version="2", manifest={"jobs": {}})
    _run("workspace_apps", "0020_job_repo_says_its_owner")
    old.refresh_from_db()
    none.refresh_from_db()
    assert old.manifest == {"jobs": {"b": {"repo": "dimagi-internal/tools"}}} and none.manifest == {"jobs": {}}
