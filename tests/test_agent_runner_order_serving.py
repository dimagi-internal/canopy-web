"""Which runners an agent's runner order may name, and what it says about those it can't use.

A runner serves its OWNER's workspaces where it is enrolled (`routing.runner_tenant_slugs`),
never `Runner.workspace`. A laptop paired in one tree and enrolled in another (`spans_trees`)
claims the second tree's turns, so the routing write must accept it there too; a box that
cannot run the agent is named with why and who can change it (`routing.why_cannot_run`).
"""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.agents.models import Agent, AgentAdmin
from apps.harness import routing
from apps.harness.models import Runner, RunnerEnrollment
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def family(client):
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    dimagi = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    home = Workspace.objects.create(slug="marshellis", display_name="Marshellis", created_by=jj)
    for ws in (dimagi, home):
        WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    bailey = Agent.objects.create(slug="bailey", name="Bailey", workspace=home, owner=jj)
    laptop = Runner.objects.create(name="jj-mbp-cdp", kind=Runner.EMDASH, owner=jj, workspace=dimagi,
                                   status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
                                   capabilities={"agents": ["ada", "hal"]})
    for ws in (dimagi, home):
        RunnerEnrollment.objects.get_or_create(runner=laptop, workspace=ws)
    office = Runner.objects.create(name="office-box", kind=Runner.EMDASH, owner=jj, workspace=dimagi,
                                   status=Runner.ONLINE, last_heartbeat_at=timezone.now(), capabilities={})
    RunnerEnrollment.objects.get_or_create(runner=office, workspace=dimagi)
    client.force_login(jj)
    return {"client": client, "jj": jj, "bailey": bailey, "laptop": laptop, "office": office,
            "dimagi": dimagi}


def _put(client, *runners):
    return client.put("/api/agents/bailey/runners", content_type="application/json",
                      data={"runners": [{"runner_id": str(r.pk), "enabled": True} for r in runners]})


def test_a_laptop_enrolled_in_the_agents_tree_goes_in_its_order_wherever_it_was_paired(family):
    # Paired in dimagi, enrolled in marshellis too: the claim serves Bailey from it, so the
    # order takes it, whatever its self-declared `capabilities.agents` says.
    assert "marshellis" in routing.runner_tenant_slugs(family["laptop"])
    res = _put(family["client"], family["laptop"])
    assert res.status_code == 200, res.content
    assert res.json()[0]["runner_name"] == "jj-mbp-cdp" and res.json()[0]["cannot_run"] == ""


def test_a_box_you_administer_that_does_not_serve_the_tree_is_refused_with_the_remedy(family):
    res = _put(family["client"], family["office"])
    assert res.status_code == 422
    detail = res.json()["detail"]
    assert "office-box does not serve 'marshellis'" in detail
    assert "enrolled in 'marshellis'" in detail and f"/api/harness/runners/{family['office'].pk}/workspaces" in detail
    assert "unknown" not in detail


def test_the_order_marks_a_box_that_cannot_run_the_agent_and_says_who_can_fix_it(family):
    assert _put(family["client"], family["laptop"]).status_code == 200
    # The box's owner stops being able to hold Bailey: no longer its owner nor an owner there.
    other = get_user_model().objects.create_user(username="mo", email="mo@example.com")
    WorkspaceMembership.objects.create(workspace=family["bailey"].workspace, user=other,
                                       role=WorkspaceMembership.OWNER)
    Agent.objects.filter(pk=family["bailey"].pk).update(owner=other)
    WorkspaceMembership.objects.filter(workspace_id="marshellis", user=family["jj"]).update(
        role=WorkspaceMembership.EDITOR)
    row = family["client"].get("/api/agents/bailey/runners").json()[0]
    assert row["cannot_run"].startswith("jj-mbp-cdp's owner is not an admin of bailey")
    assert "PUT /api/agents/bailey/admins/" in row["cannot_run"]
    AgentAdmin.objects.create(agent=family["bailey"], user=family["jj"], granted_by=other)
    assert family["client"].get("/api/agents/bailey/runners").json()[0]["cannot_run"] == ""


def test_why_cannot_run_names_the_enrollment_a_box_is_missing(family):
    RunnerEnrollment.objects.filter(runner=family["laptop"], workspace_id="marshellis").delete()
    why = routing.why_cannot_run(family["laptop"], family["bailey"])
    assert why.startswith("jj-mbp-cdp does not serve 'marshellis'")
    assert routing.why_cannot_run(family["office"], Agent.objects.create(
        slug="ada", name="Ada", workspace=family["dimagi"], owner=family["jj"])) == ""
