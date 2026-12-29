"""A stored agent's own tests run before its draft goes live (`agent_definitions.checks`)."""
from __future__ import annotations

import gzip
import io
import tarfile

import pytest

from apps.agents.models import AgentAdmin, AgentDefinitionRevision
from apps.approvals import services as approvals
from apps.harness import claim, turn_close
from apps.harness.models import Runner, Turn
from tests.fixtures.accounts import stepped_up as _browser
from tests.fixtures.stored_agents import SLUG, _draft, _post, _runner_client

pytestmark = pytest.mark.django_db(transaction=True)

CAPS = {"sessions": True, "jobs": True, "definition_checks": True}


@pytest.fixture
def tests_before_publishing():
    """On, as canopy runs."""


def _publish(client, number=2, **body):
    return _post(client, f"/api/agents/{SLUG}/definition/revisions/{number}/publish", body)


def _rev(number=2):
    return AgentDefinitionRevision.objects.get(agent__slug=SLUG, number=number)


@pytest.fixture
def box(w, agent):
    client, runner = _runner_client(w["owner"], w["ws"], agent)
    runner.capabilities = CAPS
    runner.save(update_fields=["capabilities"])
    runner.client = client
    return runner


def _asked(w):
    """A draft whose publish has been asked for: the check's turn."""
    assert _draft(_browser(w["owner"])).status_code == 201
    r = _publish(_browser(w["owner"]))
    assert r.status_code == 200, r.content
    assert (r.json()["status"], r.json()["check"]["status"]) == ("draft", "running")
    return Turn.objects.get(pk=r.json()["check"]["turn_id"])


def _end(turn, status, note=""):
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    turn.refresh_from_db()
    assert turn_close.close_turn(turn, status, note=note, from_states=[Turn.RUNNING])


def test_passing_tests_publish_the_draft_as_the_person_who_asked(w, agent, box):
    turn = _asked(w)
    assert (turn.job, turn.job_repo, turn.routing, turn.prompt) == (
        "check", f"canopy:{_rev().pk}", Turn.CLOUD_ONLY, "")
    agent.refresh_from_db()
    assert agent.live_revision.number == 1
    _end(turn, Turn.DONE, "The job finished (exit code 0).")
    agent.refresh_from_db()
    rev = agent.live_revision
    assert (rev.number, rev.status, rev.published_by, rev.publish_check["status"]) == (
        2, "published", w["owner"], "passed")


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST])
def test_a_check_that_does_not_pass_leaves_the_draft_and_says_why(w, agent, box, status):
    _end(_asked(w), status, "The job failed with exit code 1.\nLast lines:\nassert 1 == 2")
    agent.refresh_from_db()
    assert agent.live_revision.number == 1
    seen = _browser(w["owner"]).get(f"/api/agents/{SLUG}/definition").json()["draft"]
    assert seen["status"] == "draft" and seen["check"]["status"] == "failed"
    assert "assert 1 == 2" in seen["check"]["note"]
    again = _publish(_browser(w["owner"])).json()["check"]     # asking again tests again
    assert again["status"] == "running" and again["turn_id"] != seen["check"]["turn_id"]


def test_asking_twice_runs_one_check(w, agent, box):
    turn = _asked(w)
    assert _publish(_browser(w["admin"])).json()["check"]["turn_id"] == str(turn.pk)
    assert Turn.objects.filter(job="check").count() == 1


def test_one_who_is_no_longer_an_admin_publishes_nothing(w, agent, box):
    assert _draft(_browser(w["owner"])).status_code == 201
    turn = Turn.objects.get(pk=_publish(_browser(w["admin"])).json()["check"]["turn_id"])
    AgentAdmin.objects.filter(agent=agent, user=w["admin"]).delete()
    _end(turn, Turn.DONE)
    agent.refresh_from_db()
    assert agent.live_revision.number == 1
    assert "no longer" in _rev().publish_check["note"]


def test_what_goes_live_is_what_was_tested(w, agent, box):
    """Another draft goes live while this one is tested: it is brought onto that and tested again."""
    turn = _asked(w)
    owner = _browser(w["owner"])
    assert _post(owner, f"/api/agents/{SLUG}/definition/drafts", {
        "base": 1, "branch": "other", "message": "", "changes": [{"path": "notes.md", "content": "hi\n"}],
    }).status_code == 201
    assert _publish(owner, 3, skip_checks=True).json()["status"] == "published"
    _end(turn, Turn.DONE)
    agent.refresh_from_db()
    assert agent.live_revision.number == 3
    check = _rev().publish_check
    assert check["status"] == "running" and check["turn"] != str(turn.pk)
    _end(Turn.objects.get(pk=check["turn"]), Turn.DONE)
    agent.refresh_from_db()
    assert agent.live_revision.number == 4
    assert {"notes.md", "skills/trail/SKILL.md"} <= set(agent.live_revision.tree)


def test_a_replaced_draft_is_not_published_by_the_old_ones_check(w, agent, box):
    turn = _asked(w)
    assert _draft(_browser(w["owner"]), changes=[{"path": "notes.md", "content": "x\n"}],
                  replaces=2).status_code == 201
    _end(turn, Turn.DONE)
    agent.refresh_from_db()
    assert agent.live_revision.number == 1


def test_skipping_is_asked_for_and_recorded(w, agent, box):
    assert _draft(_browser(w["owner"])).status_code == 201
    got = _publish(_browser(w["owner"]), skip_checks=True).json()
    assert got["status"] == "published" and got["check"]["status"] == "skipped"
    assert "olive@dimagi.com" in got["check"]["note"]


def test_a_definition_without_tests_is_published_at_once(w, agent, box):
    live = agent.live_revision
    gone = [{"path": p, "content": None} for p in live.tree if p.startswith("tests/")]
    assert gone and _draft(_browser(w["owner"]), changes=gone).status_code == 201
    got = _publish(_browser(w["owner"])).json()
    assert got["status"] == "published" and got["check"] is None


@pytest.fixture
def no_checker(w, agent):
    """A runner that takes the agent's work and cannot run its tests."""
    _, runner = _runner_client(w["owner"], w["ws"], agent)
    runner.capabilities = {**CAPS, "definition_checks": False}
    runner.save(update_fields=["capabilities"])


def test_where_no_runner_can_a_publish_that_says_nothing_is_refused(w, agent, no_checker):
    assert _draft(_browser(w["owner"])).status_code == 201
    r = _publish(_browser(w["owner"]))
    assert r.status_code == 409 and r.json()["error"] == "no_checker"
    assert b"no_checker" in r.content[:400]     # what the CLI keeps of a refusal, and acts on
    assert not Turn.objects.filter(job="check").exists() and _rev().publish_check == {}


def test_where_no_runner_can_the_publisher_runs_them_on_that_exact_draft(w, agent, no_checker):
    root = _draft(_browser(w["owner"])).json()["root_sha256"]
    assert _publish(_browser(w["owner"]), tested="0" * 64).status_code == 409
    got = _publish(_browser(w["owner"]), tested=root).json()
    assert got["status"] == "published" and got["check"]["status"] == "passed"
    assert "by the publisher (olive@dimagi.com)" in got["check"]["note"]


def test_the_publishers_word_does_not_replace_a_runner_that_can(w, agent, box):
    root = _draft(_browser(w["owner"])).json()["root_sha256"]
    assert _publish(_browser(w["owner"]), tested=root).json()["check"]["status"] == "running"


def test_only_a_box_that_says_so_takes_it_and_only_it_reads_the_draft(w, agent, box):
    turn = _asked(w)
    old_client, old = _runner_client(w["owner"], w["ws"], agent)
    old.capabilities = {"sessions": True, "jobs": True}
    old.save(update_fields=["capabilities"])
    url = f"/api/agents/{SLUG}/definition/checks/{turn.pk}/archive"
    assert claim.claim_next_turn(old) is None
    assert box.client.get(url).status_code == 404              # not claimed yet
    assert claim.claim_next_turn(box).pk == turn.pk
    got = box.client.get(url)
    assert got.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(got.content))) as tar:
        assert "skills/trail/SKILL.md" in tar.getnames()
    assert old_client.get(url).status_code == 404
    assert _browser(w["owner"]).get(url).status_code == 404
    _end(turn, Turn.DONE)
    assert box.client.get(url).status_code == 404


def _approved(w):
    """The agent's own draft, approved by its owner."""
    req = _draft(_browser(w["bot"])).json()["approval_id"]
    return approvals.decide(req, w["owner"], "approve", stepped_up=True)


def test_an_approval_where_no_runner_can_leaves_a_draft_until_its_tests_pass(w, agent, no_checker):
    req = _approved(w)
    assert (req.status, req.result["status"]) == ("done", "draft")
    agent.refresh_from_db()
    check = _rev().publish_check
    assert agent.live_revision.number == 1 and check["status"] == "running"
    assert "No machine" in check["note"]
    turn = Turn.objects.get(pk=check["turn"])
    assert turn.status == Turn.QUEUED
    Runner.objects.filter(owner=w["owner"]).update(capabilities=CAPS)      # a machine that can comes along
    assert claim.claim_next_turn(Runner.objects.get(owner=w["owner"])).pk == turn.pk
    _end(turn, Turn.DONE)
    agent.refresh_from_db()
    assert (agent.live_revision.number, agent.live_revision.publish_check["status"]) == (2, "passed")
    assert agent.live_revision.published_by == w["owner"]


def test_an_approved_draft_whose_waiting_tests_fail_stays_a_draft(w, agent, no_checker):
    _approved(w)
    _end(Turn.objects.get(pk=_rev().publish_check["turn"]), Turn.FAILED, "assert 1 == 2")
    agent.refresh_from_db()
    assert agent.live_revision.number == 1 and _rev().publish_check["status"] == "failed"


@pytest.mark.parametrize("how", ["skip_checks", "tested"])
def test_a_draft_waiting_for_a_machine_can_still_be_published_the_recorded_ways(w, agent, no_checker, how):
    _approved(w)
    turn = Turn.objects.get(pk=_rev().publish_check["turn"])
    owner = _browser(w["owner"])
    assert _publish(owner).json()["error"] == "no_checker"      # what makes the CLI run them itself
    assert _rev().publish_check["status"] == "running"
    body = {"skip_checks": True} if how == "skip_checks" else {"tested": _rev().root_sha256}
    got = _publish(owner, **body).json()
    assert (got["status"], got["check"]["status"]) == (
        "published", "skipped" if how == "skip_checks" else "passed")
    turn.refresh_from_db()
    assert turn.status == Turn.CANCELLED                        # nobody waits for a machine any more


def test_discarding_a_draft_that_waits_for_a_machine_ends_the_wait(w, agent, no_checker):
    _approved(w)
    turn = Turn.objects.get(pk=_rev().publish_check["turn"])
    assert _post(_browser(w["owner"]), f"/api/agents/{SLUG}/definition/revisions/2/discard", {}).status_code == 200
    turn.refresh_from_db()
    assert turn.status == Turn.CANCELLED


def test_the_approval_says_an_untested_draft_waits(w, agent, no_checker):
    from apps.approvals.models import ApprovalRequest

    req = ApprovalRequest.objects.get(pk=_draft(_browser(w["bot"])).json()["approval_id"])
    plan = "\n".join(req.plan)
    assert "stays a draft" in plan and "without them" not in plan
