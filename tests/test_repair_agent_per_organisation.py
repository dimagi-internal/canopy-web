"""Each organisation names the agent that looks into its failures, and a failure never leaves it."""
from __future__ import annotations

import importlib
import uuid

import pytest
from django.apps import apps as django_apps
from django.utils import timezone

from apps.agents.models import Agent
from apps.attention.models import Alert
from apps.harness import alert_work, auto_debug, services
from apps.harness.models import FailureInvestigation, RepairAgent, Runner, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from apps.workspaces.testing import a_user
from tests.fixtures.accounts import logged_in
from tests.fixtures.repair_agent import looks_into_failures

pytestmark = pytest.mark.django_db
NOTE = "the box could not start Claude"


def _organisation(slug: str, repairer: str):
    owner, admin, login = a_user(f"{slug}-owner@x.org"), a_user(f"{slug}-admin@x.org"), a_user(f"{repairer}@x.org")
    ws = Workspace.objects.create(slug=slug, display_name=slug.title(), created_by=owner)
    below = Workspace.objects.create(slug=f"{slug}-division", display_name="Division", created_by=owner, parent=ws)
    for user, role in ((owner, "owner"), (admin, "admin"), (login, "editor")):
        WorkspaceMembership.objects.create(workspace=ws, user=user, role=role)
    agent = Agent.objects.create(slug=repairer, name=repairer.title(), workspace=ws, owner=owner, user=login)
    worker = Agent.objects.create(slug=f"{slug}-worker", name="Worker", workspace=below, owner=owner)
    return {"ws": ws, "below": below, "owner": owner, "admin": admin, "agent": agent, "worker": worker}


@pytest.fixture
def dimagi():
    org = _organisation("dimagi", "ada")
    looks_into_failures(org["agent"])
    return org


@pytest.fixture
def acme():
    return _organisation("acme", "fixer")


def _fail(org, note=NOTE):
    box = Runner.objects.get_or_create(name="box", workspace=org["ws"], defaults={"kind": Runner.CLOUD})[0]
    turn = Turn.objects.create(agent=org["worker"], origin="api", idempotency_key=str(uuid.uuid4()), status=Turn.RUNNING,
                               claimed_by=box, claimed_at=timezone.now(), session_key="s")
    return services.finish_turn(turn, status=Turn.FAILED, result_note=note)


def _url(org):
    return f"/api/workspaces/{org['ws'].slug}/repair-agent"


def _name(client, org, slug):
    return client.put(_url(org), {"agent": slug}, content_type="application/json")


def test_an_organisation_that_named_nobody_gets_no_agent_and_its_admin_is_told(dimagi, acme):
    _fail(acme)
    assert not auto_debug.debug_turns().exists() and not FailureInvestigation.objects.exists()
    assert not Alert.objects.filter(kind="turn_failure").exists() and alert_work.steward_for("acme") is None
    said = logged_in(acme["admin"]).get(_url(acme)).json()
    assert said == {"organisation": "acme", "team": False, "agent": None, "can_set": True,
                    "candidates": [{"slug": "fixer", "name": "Fixer"}]}


def test_the_same_failure_in_two_organisations_is_two_investigations_each_with_its_own_agent(dimagi, acme):
    assert _name(logged_in(acme["admin"]), acme, "fixer").status_code == 200
    ours, theirs = _fail(dimagi), _fail(acme)
    _fail(acme)
    first, second = FailureInvestigation.objects.order_by("pk")
    assert first.fingerprint == second.fingerprint
    assert (first.workspace_id, first.debug_turn.agent.slug, first.turn_ids) == ("dimagi", "ada", [str(ours.pk)])
    assert (second.workspace_id, second.debug_turn.agent.slug, second.occurrences) == ("acme", "fixer", 2)
    assert str(theirs.pk) not in first.debug_turn.prompt and str(ours.pk) not in second.debug_turn.prompt
    # Each agent, and each organisation's admins, handle their own only.
    for org, own, other in ((dimagi, first, second), (acme, second, first)):
        for user in (org["agent"].user, org["admin"]):
            c = logged_in(user)
            assert c.get(f"/api/harness/failure-investigations/{own.pk}").status_code == 200
            assert c.get(f"/api/harness/failure-investigations/{other.pk}").status_code == 404
    assert {a.workspace_id: a.handler_agent.slug for a in Alert.objects.filter(kind="turn_failure")} == {
        "dimagi": "ada", "acme": "fixer"}


def test_an_agent_without_the_command_is_asked_in_words(dimagi, acme):
    looks_into_failures(acme["agent"], command=False)
    _fail(dimagi)
    _fail(acme)
    ours, theirs = (auto_debug.debug_turns(slug).get().prompt.split("\n")[0] for slug in ("dimagi", "acme"))
    assert ours.startswith("/ada:debug-failure --investigation ")
    assert theirs.startswith("Look into failure investigation ") and "ada" not in theirs


def test_one_organisations_storm_neither_spends_anothers_cap_nor_carries_its_failures(dimagi, acme, settings):
    settings.CANOPY_AUTO_DEBUG_MAX_PER_HOUR = 1
    looks_into_failures(acme["agent"])
    _fail(acme)
    _fail(acme, "a second fault entirely")
    assert FailureInvestigation.objects.get(status="held").workspace_id == "acme"
    _fail(dimagi)
    assert auto_debug.debug_turns("dimagi").get().origin_ref["carries"] == []


def test_who_may_name_it_and_whom(dimagi, acme):
    admin = logged_in(acme["admin"])
    member = a_user("acme-member@x.org")
    WorkspaceMembership.objects.create(workspace=acme["ws"], user=member, role="editor")
    WorkspaceMembership.objects.create(workspace=acme["ws"], user=dimagi["agent"].user, role="admin")
    assert _name(logged_in(member), acme, "fixer").status_code == 403
    assert _name(logged_in(dimagi["admin"]), acme, "fixer").status_code == 404
    refused = _name(logged_in(dimagi["agent"].user), acme, "fixer")     # an admin, but no person
    assert refused.status_code == 403 and "a person" in refused.json()["detail"]
    # Not another organisation's agent, not one with no login of its own, not one of a workspace below.
    for slug in ("ada", "acme-worker", "nobody"):
        assert _name(admin, acme, slug).status_code == 422
    below = admin.put(f"/api/workspaces/{acme['below'].slug}/repair-agent", {"agent": "fixer"}, content_type="application/json")
    assert below.status_code == 422 and "in acme" in below.json()["detail"]
    assert RepairAgent.objects.get().workspace_id == "dimagi"
    assert _name(admin, acme, "fixer").json()["agent"] == {"slug": "fixer", "name": "Fixer"}
    assert _name(admin, acme, "").json()["agent"] is None


def test_a_team_is_told_its_failures_stay_with_its_own_people(dimagi):
    team = Workspace.objects.create(slug="dimagi-team", display_name="Team", kind="team", parent=dimagi["ws"],
                                    created_by=dimagi["owner"])
    WorkspaceMembership.objects.create(workspace=team, user=dimagi["admin"], role="admin")
    said = logged_in(dimagi["admin"]).get(f"/api/workspaces/{team.slug}/repair-agent").json()
    assert said["team"] and said["agent"] is None and not said["can_set"]


def test_an_agent_that_moved_to_another_organisation_no_longer_has_it(dimagi, acme):
    looks_into_failures(acme["agent"])
    Agent.objects.filter(pk=acme["agent"].pk).update(workspace=dimagi["ws"])
    _fail(acme)
    assert not auto_debug.debug_turns().exists()
    assert logged_in(acme["admin"]).get(_url(acme)).json()["agent"] is None


def test_dimagi_keeps_ada_and_no_other_organisation_is_given_an_agent(dimagi, acme):
    """The one-time copy of the setting this replaces. Delete once it has run."""
    RepairAgent.objects.all().delete()
    importlib.import_module("apps.harness.migrations.0196_name_the_agent_that_had_it").keep(django_apps, None)
    assert [(r.workspace_id, r.agent.slug) for r in RepairAgent.objects.all()] == [("dimagi", "ada")]
