"""Which mailboxes a runner can READ is reported by the runner, not configured.

A hand-kept `mailboxes` map in ~/.canopy/runner.json would go unnoticed: a box with `{}`
there would still be rung by the push doorbell (which only knows agent assignments)
and silently ignore every ring. Instead the runner probes —
a gog token for the address that answers a one-message search — and reports the
readable list on its heartbeat. The doorbell rings only boxes that can read the
address, the mailbox page shows who can, and a runner that has never reported
(older code) is UNKNOWN and keeps being rung.
"""
from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.auth.models import User

from apps.harness.models import RunnerAssignment
from apps.inbound import services
from apps.inbound.models import InboundMailbox, InboundPushConfig
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import browser_of_owner, dimagi_of_owner, outside_owner_signs_up
from tests.fixtures.agents import eva_in_workspace
from tests.fixtures.built_once import built_once
from tests.fixtures.runners import heartbeat as _beat
from tests.fixtures.runners import online_runner

pytestmark = pytest.mark.django_db

ADDRESS = "eva@dimagi-ai.com"

owner = built_once(outside_owner_signs_up)
workspace = built_once(dimagi_of_owner)
agent = built_once(eva_in_workspace)


@built_once
def mailbox(agent):
    return InboundMailbox.objects.create(address=ADDRESS, agent=agent)


def _runner(owner, workspace, name="jj-mbp-cdp", **kw):
    return online_runner(name, owner, workspace=workspace, ready=True, **kw)


client = built_once(browser_of_owner)


# ── the heartbeat report ─────────────────────────────────────────────────────


def test_a_reported_list_is_stored_lowercased_and_stamped(client, owner, workspace):
    runner = _runner(owner, workspace)
    assert _beat(client, runner, mailboxes_readable=["Eva@Dimagi-AI.com", ""]).status_code == 200
    runner.refresh_from_db()
    assert runner.mailboxes_readable == [ADDRESS]
    assert runner.mailboxes_checked_at is not None


def test_an_absent_report_leaves_the_stored_list_alone(client, owner, workspace):
    """None is "not reported this beat" — a lease renewal or an older runner —
    and must not wipe what the last probe found."""
    runner = _runner(owner, workspace, mailboxes_readable=[ADDRESS])
    assert _beat(client, runner).status_code == 200
    runner.refresh_from_db()
    assert runner.mailboxes_readable == [ADDRESS]
    assert runner.mailboxes_checked_at is None


def test_an_empty_report_is_a_real_answer(client, owner, workspace):
    runner = _runner(owner, workspace, mailboxes_readable=[ADDRESS])
    _beat(client, runner, mailboxes_readable=[])
    runner.refresh_from_db()
    assert runner.mailboxes_readable == []


def test_the_runner_list_serves_what_was_reported(client, owner, workspace):
    runner = _runner(owner, workspace)
    _beat(client, runner, mailboxes_readable=[ADDRESS])
    rows = client.get("/api/harness/runners/").json()
    row = next(r for r in rows if r["id"] == str(runner.id))
    assert row["mailboxes_readable"] == [ADDRESS]
    assert row["mailboxes_checked_at"]


# ── the doorbell ─────────────────────────────────────────────────────────────


def test_the_doorbell_skips_a_runner_that_cannot_read_the_mailbox(mailbox, agent, owner, workspace):
    """Assigned, online, holds no token — ringing it does nothing."""
    blind = _runner(owner, workspace, mailboxes_readable=[])
    RunnerAssignment.objects.create(agent=agent, runner=blind, rank=0)
    assert services.online_runners_for(mailbox) == []


def test_the_doorbell_rings_a_runner_that_reports_it_can_read(mailbox, agent, owner, workspace):
    reader = _runner(owner, workspace, mailboxes_readable=[ADDRESS])
    blind = _runner(owner, workspace, name="cloud-ec2-1", mailboxes_readable=["hal@dimagi-ai.com"])
    RunnerAssignment.objects.create(agent=agent, runner=blind, rank=0)
    RunnerAssignment.objects.create(agent=agent, runner=reader, rank=1)
    with mock.patch("apps.inbound.services.publish") as pub:
        rang = services.ring(mailbox)
    assert [r.name for r in rang] == ["jj-mbp-cdp"]
    assert pub.call_count == 1


def test_a_runner_that_never_reported_is_still_rung(mailbox, agent, owner, workspace):
    """Backwards compatible: an older runner sends nothing, which is UNKNOWN."""
    legacy = _runner(owner, workspace)
    assert legacy.mailboxes_readable is None
    RunnerAssignment.objects.create(agent=agent, runner=legacy, rank=0)
    assert services.online_runners_for(mailbox) == [legacy]


def test_the_comparison_ignores_case(mailbox, agent, owner, workspace):
    runner = _runner(owner, workspace, mailboxes_readable=["EVA@dimagi-ai.com"])
    RunnerAssignment.objects.create(agent=agent, runner=runner, rank=0)
    assert services.online_runners_for(mailbox) == [runner]


# ── visibility on the mailbox list ───────────────────────────────────────────


def test_the_mailbox_list_names_its_readers(client, mailbox, agent, owner, workspace):
    routed_blind = _runner(owner, workspace, mailboxes_readable=[])
    legacy = _runner(owner, workspace, name="old-laptop")
    reporter = _runner(owner, workspace, name="cloud-ec2-1", mailboxes_readable=[ADDRESS])
    RunnerAssignment.objects.create(agent=agent, runner=routed_blind, rank=0)
    RunnerAssignment.objects.create(agent=agent, runner=legacy, rank=1)
    readers = client.get("/api/inbound/mailboxes/dimagi").json()["items"][0]["readers"]
    by_name = {r["runner"]: r for r in readers}
    assert set(by_name) == {"jj-mbp-cdp", "old-laptop", "cloud-ec2-1"}
    assert by_name["jj-mbp-cdp"]["can_read"] is False
    assert by_name["old-laptop"]["can_read"] is None, "never reported is unknown, not no"
    assert by_name["cloud-ec2-1"]["can_read"] is True, "a reporter counts even unrouted"
    assert by_name["cloud-ec2-1"]["status"] == "online"
    assert reporter.pk  # (fixture used)


def test_another_tenants_runner_is_never_named(client, mailbox, owner, workspace):
    stranger = User.objects.create_user("o2", "o2@example.org", "pw")
    other_ws = Workspace.objects.create(slug="other", display_name="Other", created_by=stranger)
    WorkspaceMembership.objects.create(user=stranger, workspace=other_ws,
                                       role=WorkspaceMembership.OWNER)
    _runner(stranger, other_ws, name="their-box", mailboxes_readable=[ADDRESS])
    readers = client.get("/api/inbound/mailboxes/dimagi").json()["items"][0]["readers"]
    assert readers == []


# ── what the runner's probe reads ────────────────────────────────────────────


def test_runner_mailboxes_carry_the_agent_and_include_topicless_rows(client, mailbox, workspace):
    """The probe needs every mailbox as a candidate — a workspace with no watch
    topic still has mail to read — and the agent each one belongs to."""
    items = client.get("/api/inbound/runner-mailboxes").json()["items"]
    assert items == [{"address": ADDRESS, "agent_slug": "eva", "watch_topic": "", "serves": None}]
    InboundPushConfig.objects.create(workspace=workspace, watch_topic="projects/p/topics/t")
    items = client.get("/api/inbound/runner-mailboxes").json()["items"]
    assert items == [{"address": ADDRESS, "agent_slug": "eva",
                      "watch_topic": "projects/p/topics/t", "serves": None}]


def test_a_named_runner_is_told_which_agents_it_may_use_the_logins_of(client, mailbox, agent, owner, workspace):
    """Else a laptop asks for an agent it does not run every half hour, and is refused every time."""
    colleague = User.objects.create_user("o3", "o3@dimagi.com", "pw")
    agent.owner = colleague  # its owner's own laptop may always use it
    agent.save(update_fields=["owner"])
    box = _runner(owner, workspace)

    def serves(runner):
        [row] = client.get(f"/api/inbound/runner-mailboxes?runner={runner.pk}").json()["items"]
        return row["serves"]

    assert serves(box) is False
    RunnerAssignment.objects.create(agent=agent, runner=box, rank=0)
    assert serves(box) is True
    assert serves(_runner(colleague, workspace, name="theirs")) is None, "someone else's runner is not answered for"
