"""Sending an agent's work to a machine that lacks its Google sign-in says so, at once and until it is fixed.

An agent's Google work ran on its owner's laptop alone; a routing rule moved its turns to a cloud machine that
never had its sign-in, and every calendar request failed there for a month. The machine had said so in its own
report. Now the answer to every routing write (and read) carries a `warning` on such a machine, and the agent's
people have it in their attention until a sign-in arrives. Who runs what does not change.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agents import alerts_google_sign_in as src
from apps.agents import google_sign_in, mailbox
from apps.agents.models import Agent, AgentBootstrapReport, AgentCredential
from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness.models import Runner, RunnerAssignment, WorkspaceRunnerOrder
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import user_named as _user
from tests.fixtures.runners import online_runner

pytestmark = pytest.mark.django_db

EVA = "eva@example.org"
NOT_STAGED = "ok: canopy-hosted email; google sign-in (optional, for Drive/Docs) not staged: no OAuth client file"


@pytest.fixture
def world(client, monkeypatch):
    jj, member = _user("jj"), _user("member")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=ws, user=member, role=WorkspaceMembership.VIEWER)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=jj, email=EVA)
    cloud = online_runner("cloud-1", jj, kind=Runner.CLOUD, workspace=ws)
    laptop = online_runner("laptop", jj, kind=Runner.EMDASH, workspace=ws)
    client.force_login(jj)
    monkeypatch.setattr(alerts, "SOURCES", [src.__name__])
    return {"client": client, "jj": jj, "member": member, "ws": ws, "eva": eva, "cloud": cloud, "laptop": laptop}


def _hosted(monkeypatch):
    monkeypatch.setattr(mailbox, "describe", lambda agent: {"kind": "hosted", "verified": True})


def _said(world, *, runner="cloud-1", ok=False, turn_ready=None, detail="No auth for gmail", **more):
    row, _ = AgentBootstrapReport.objects.update_or_create(agent=world["eva"], runner_name=runner, defaults={
        "mailbox_ok": ok, "turn_ready": turn_ready, "detail": detail, **more})
    return row


def _token(world, *, ago=dt.timedelta(0)):
    row = AgentCredential.objects.create(agent=world["eva"], name="gog-token")
    AgentCredential.objects.filter(pk=row.pk).update(updated_at=timezone.now() - ago)


def _warnings(world):
    return google_sign_in.warnings(world["eva"], [world["cloud"], world["laptop"]])


def _put(world, path, body):
    r = world["client"].put(f"/api/agents/eva/{path}", data=body, content_type="application/json")
    assert r.status_code == 200, r.content
    return r.json()


def test_every_routing_answer_warns_of_a_machine_without_the_sign_in(world):
    _said(world)
    runners = [{"runner_id": str(world[k].pk), "enabled": True} for k in ("cloud", "laptop")]
    rule = {"runners": runners, "strict": True}
    answers = [
        _put(world, "runners", {"runners": runners}),
        _put(world, "runner-rules", {"rules": [{"source": "email", **rule}]}),
        _put(world, "runner-rules/slack", rule),
        _put(world, "actor-routes/someone@example.org", {**rule, "sources": ["email"]})[0]["runners"],
        world["client"].get("/api/agents/eva/runners").json(),
    ]
    for rows in answers:
        said = {r["runner_name"]: r["warning"] for r in rows}
        assert "cloud-1" in said["cloud-1"] and "Google" in said["cloud-1"] and "Settings" in said["cloud-1"], said
        assert said["laptop"] == "", "a machine that said nothing is not warned of"
    assert RunnerAssignment.objects.filter(agent=world["eva"], source="", enabled=True).count() == 2, "it only warns"


def test_an_agent_whose_mail_canopy_hosts_is_warned_of_too(world, monkeypatch):
    """The reported case: such an agent's machine calls its mailbox fine, and says only in passing that Google is not."""
    _hosted(monkeypatch)
    _said(world, ok=True, turn_ready=True, detail=NOT_STAGED)
    assert set(_warnings(world)) == {world["cloud"].pk}
    # It was never stored anywhere a machine could get it from: the agent names a Google account, the machine has none.
    _said(world, ok=True, turn_ready=True, detail="ok: canopy-hosted email")
    assert _warnings(world) == {}, "an agent that uses no Google has nothing missing"
    Agent.objects.filter(pk=world["eva"].pk).update(google_account="eva@example.com")
    world["eva"].refresh_from_db()
    assert set(_warnings(world)) == {world["cloud"].pk}
    _said(world, ok=True, turn_ready=True, detail="ok: Google sign-in staged (Drive/Docs)", gog_client="canopy-web",
          client_creds_ok=True)
    assert _warnings(world) == {}


@pytest.mark.parametrize("report", [
    {"ok": True, "turn_ready": True}, {"ok": False, "turn_ready": True},
    {"ok": False, "detail": "repo: could not materialize the agent's code"},  # it never got as far as Google
])
def test_a_machine_that_did_not_find_it_missing_is_not_warned_of(world, report):
    _said(world, **report)
    assert _warnings(world) == {}


NOT_TRIED = ("verify: no .claude-plugin/plugin.json in /home/x/agents/eva \u2014 run this from an agent repo root, or pass "
             "--agent <slug> to act as that agent from anywhere")


def test_a_sign_in_that_arrived_before_the_agents_code_is_not_missing(world):
    """A fleet machine gets the sign-in before the agent's first turn there brings its code, and cannot try it yet."""
    _said(world, detail=NOT_TRIED, gog_client="canopy", client_creds_ok=True)
    assert _warnings(world) == {}
    _said(world, detail=f"token: no gog token on canopy-web for eva; {NOT_TRIED}", gog_client="", client_creds_ok=False)
    assert set(_warnings(world)) == {world["cloud"].pk}, "that it never arrived shows without the code"
    _said(world, detail="gmail: token refused", gog_client="canopy", client_creds_ok=True, turn_ready=False)
    assert set(_warnings(world)) == {world["cloud"].pk}, "nor does arriving excuse one that was tried and refused"


def test_an_agent_with_no_google_account_has_none_to_miss(world):
    _said(world, detail="canopy-web records no mailbox for eva \u2014 Gmail not set up")
    assert _warnings(world)
    Agent.objects.filter(pk=world["eva"].pk).update(email="", google_account="")
    world["eva"].refresh_from_db()
    assert _warnings(world) == {}


def test_a_report_older_than_the_sign_in_stored_since_is_no_answer(world):
    _token(world, ago=dt.timedelta(hours=1))
    _said(world)
    assert _warnings(world)
    AgentCredential.objects.filter(agent=world["eva"]).update(updated_at=timezone.now() + dt.timedelta(minutes=1))
    assert _warnings(world) == {}


def test_what_the_machine_says_of_the_mailbox_now_is_the_newer_word(world):
    now = timezone.now()
    _said(world)
    Runner.objects.filter(pk=world["cloud"].pk).update(mailboxes_readable=[EVA], mailboxes_checked_at=now)
    Runner.objects.filter(pk=world["laptop"].pk).update(capabilities={"mail_unreadable": [EVA]}, mailboxes_checked_at=now)
    world["cloud"].refresh_from_db(), world["laptop"].refresh_from_db()
    assert set(_warnings(world)) == {world["laptop"].pk}


def _open():
    alerts.tick(timezone.now())
    return Alert.objects.filter(kind=src.KIND, status=Alert.OPEN)


def test_its_people_have_it_in_their_attention_until_it_is_fixed(world):
    RunnerAssignment.objects.create(agent=world["eva"], runner=world["cloud"], rank=0)
    assert not _open()
    _said(world)
    alert = _open().get()
    assert alert.title.startswith("Eva") and "cloud-1" in alert.body and alert.workspace_id == "dimagi"
    assert [a.id for a in src.actions(alert, world["jj"])] == ["connect", "dismiss"]
    assert src.actions(alert, world["member"]) == [], "somebody who cannot connect it is not asked to"
    _said(world, ok=True, turn_ready=True, detail="")
    assert not _open()


def test_it_is_raised_for_machines_its_work_goes_to_and_only_those(world):
    _said(world)
    assert not _open(), "no work of the agent's goes there"
    row = RunnerAssignment.objects.create(agent=world["eva"], runner=world["cloud"], rank=0, source="email")
    assert _open(), "a rule for one source counts"
    row.delete()
    assert not _open()
    WorkspaceRunnerOrder.objects.create(workspace=world["ws"], runner=world["cloud"], rank=0)
    assert _open(), "and so does the workspace's order, which it follows"
    Runner.objects.filter(pk=world["cloud"].pk).update(status=Runner.RETIRED)
    assert not _open()


def test_it_asks_no_more_queries_for_more_agents(world):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    RunnerAssignment.objects.create(agent=world["eva"], runner=world["cloud"], rank=0)
    AgentBootstrapReport.objects.create(agent=world["eva"], runner_name="cloud-1", mailbox_ok=True)
    counts = []
    for n in range(2):
        for i in range(n * 5):
            a = Agent.objects.create(slug=f"a{i}", name=f"A{i}", workspace=world["ws"], owner=world["jj"], email=f"a{i}@example.org")
            RunnerAssignment.objects.create(agent=a, runner=world["cloud"], rank=0)
            AgentBootstrapReport.objects.create(agent=a, runner_name="cloud-1", mailbox_ok=True)
        with CaptureQueriesContext(connection) as seen:
            src.reconcile(timezone.now())
        counts.append(len(seen))
    assert counts[0] == counts[1]
