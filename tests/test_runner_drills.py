"""Readiness drills — pinned doctor turns, report callback, per-pair outcomes.
"""
from __future__ import annotations

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.harness import services
from apps.harness import drills as harness_drills, claim
from apps.harness.models import Runner, RunnerAssignment, RunnerDrill, Turn
from apps.workspaces.testing import a_workspace

pytestmark = pytest.mark.django_db


def test_start_drill_endpoint_empty_agents_list_is_422(django_user_model):
    # payload.agents=[] must narrow to "drill nothing" (422), not be treated
    # the same as omitted/None ("drill everyone assigned").
    u = django_user_model.objects.create_user(username="o3", password="x")
    client = Client()
    client.force_login(u)
    r = Runner.objects.create(name="s3", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="echo3", name="echo3", workspace=a_workspace())
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0)

    resp = client.post(
        f"/api/harness/runners/{r.id}/drill", data={"agents": []}, content_type="application/json",
    )
    assert resp.status_code == 422, resp.content


def test_start_drill_endpoint_omitted_agents_drills_all_assigned(django_user_model):
    u = django_user_model.objects.create_user(username="o4", password="x")
    client = Client()
    client.force_login(u)
    r = Runner.objects.create(name="s4", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a1, a2 = (Agent.objects.create(slug=s, name=s, workspace=a_workspace()) for s in ("echo4", "ada4"))
    for i, a in enumerate((a1, a2)):
        RunnerAssignment.objects.create(agent=a, runner=r, rank=i)

    resp = client.post(
        f"/api/harness/runners/{r.id}/drill", data={}, content_type="application/json",
    )
    assert resp.status_code == 200, resp.content
    assert len(resp.json()) == 2


def test_start_drill_fans_out_pinned_pending_turns(django_user_model):
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="standby", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a1, a2 = (Agent.objects.create(slug=s, name=s, workspace=a_workspace()) for s in ("echo", "ada"))
    for i, a in enumerate((a1, a2)):
        RunnerAssignment.objects.create(agent=a, runner=r, rank=i)
    drills = harness_drills.start_drill(r, [a1, a2])
    assert {d.outcome for d in drills} == {RunnerDrill.OUTCOME_PENDING}
    turns = Turn.objects.filter(origin=Turn.ORIGIN_API)
    assert turns.count() == 2
    assert all(t.pinned_runner_id == r.id for t in turns)
    assert "read-only" in turns.first().prompt.lower()


def test_report_drill_resolves_outcome(django_user_model):
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="s", kind=Runner.EMDASH, capabilities={}, owner=u)
    a = Agent.objects.create(slug="echo", name="Echo", workspace=a_workspace())
    d = RunnerDrill.objects.create(runner=r, agent=a)
    harness_drills.report_drill(d, outcome="pass", summary="all checks green")
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_PASS and d.finished_at is not None


def test_failed_drill_turn_marks_drill_fail(django_user_model):
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="s", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="echo", name="Echo", workspace=a_workspace())
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0)
    [d] = harness_drills.start_drill(r, [a])
    turn = Turn.objects.get(origin=Turn.ORIGIN_API)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.CLAIMED, claimed_by=r)
    turn.refresh_from_db()
    services.finish_turn(turn, status=Turn.FAILED, result_note="claude auth expired")
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_FAIL
    assert "claude auth expired" in d.summary


def test_lost_drill_turn_marks_drill_fail(django_user_model):
    # A LOST turn is marked via sweep_expired_leases's queryset update, which
    # bypasses finish_turn entirely — so the FAILED-drill hook there never
    # fires on its own. Assert sweep_expired_leases mirrors that hook so a
    # drill whose runner disappears mid-turn doesn't strand as pending forever.
    u = django_user_model.objects.create_user(username="o5", password="x")
    r = Runner.objects.create(name="s5", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="echo5", name="Echo5", workspace=a_workspace())
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0)
    [d] = harness_drills.start_drill(r, [a])
    turn = Turn.objects.get(origin=Turn.ORIGIN_API)
    Turn.objects.filter(pk=turn.pk).update(
        status=Turn.CLAIMED, claimed_by=r,
        lease_expires_at=timezone.now() - timezone.timedelta(minutes=5),
    )
    swept = claim.sweep_expired_leases()
    assert swept == 1
    turn.refresh_from_db()
    assert turn.status == Turn.LOST
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_FAIL
    assert "lost" in d.summary.lower()
    assert d.finished_at is not None


def test_redrill_resets_to_pending(django_user_model):
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="s", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="echo", name="Echo", workspace=a_workspace())
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0)
    [d] = harness_drills.start_drill(r, [a])
    harness_drills.report_drill(d, outcome="pass", summary="ok")
    [d2] = harness_drills.start_drill(r, [a])
    assert d2.pk == d.pk and d2.outcome == RunnerDrill.OUTCOME_PENDING


# --- The drilled agent reports as ITSELF -------------------------
# Agents carry their own canopy login (per-agent PATs, `Agent.user`), and a
# well-behaved agent refuses to borrow the operator's token. The report gate is not
# runner-OWNER only: that would 404 the agent's correct report ("runner not found") and
# strand the drill pending while its turn finished DONE.


def _drilled(django_user_model, *, agent_user=None):
    owner = django_user_model.objects.create_user(username="owner", password="x")
    r = Runner.objects.create(name="box", kind=Runner.CLOUD, capabilities={}, owner=owner,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="hal", name="Hal", workspace=a_workspace(), user=agent_user)
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0)
    [d] = harness_drills.start_drill(r, [a])
    return owner, r, a, d


def _report(user, drill, outcome="pass"):
    client = Client()
    client.force_login(user)
    return client.post(f"/api/harness/drills/{drill.id}/report",
                       data={"outcome": outcome, "summary": "checks ran"},
                       content_type="application/json")


def test_drilled_agent_may_report_under_its_own_identity(django_user_model):
    hal_user = django_user_model.objects.create_user(username="hal-bot", password="x")
    _, _, _, d = _drilled(django_user_model, agent_user=hal_user)
    resp = _report(hal_user, d)
    assert resp.status_code == 200, resp.content
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_PASS


def test_runner_owner_may_still_report(django_user_model):
    owner, _, _, d = _drilled(django_user_model)
    assert _report(owner, d).status_code == 200


def test_a_stranger_may_not_report(django_user_model):
    hal_user = django_user_model.objects.create_user(username="hal-bot", password="x")
    _, _, _, d = _drilled(django_user_model, agent_user=hal_user)
    stranger = django_user_model.objects.create_user(username="stranger", password="x")
    assert _report(stranger, d).status_code == 404
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_PENDING


def test_another_agents_identity_may_not_report(django_user_model):
    # Identity is per AGENT: echo's login is not hal's.
    hal_user = django_user_model.objects.create_user(username="hal-bot", password="x")
    _, _, _, d = _drilled(django_user_model, agent_user=hal_user)
    echo_user = django_user_model.objects.create_user(username="echo-bot", password="x")
    Agent.objects.create(slug="echo", name="Echo", workspace=a_workspace(), user=echo_user)
    assert _report(echo_user, d).status_code == 404


def _finish(r, status):
    turn = Turn.objects.get(origin=Turn.ORIGIN_API)
    Turn.objects.filter(pk=turn.pk).update(status=Turn.CLAIMED, claimed_by=r)
    turn.refresh_from_db()
    services.finish_turn(turn, status=status, result_note="Readiness drill complete.")


def test_done_drill_turn_without_a_report_fails_the_drill(django_user_model):
    _, r, _, d = _drilled(django_user_model)
    _finish(r, Turn.DONE)
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_FAIL
    assert "without reporting" in d.summary
    assert d.finished_at is not None


def test_done_drill_turn_keeps_a_report_it_already_got(django_user_model):
    owner, r, _, d = _drilled(django_user_model)
    harness_drills.report_drill(d, outcome="pass", summary="all green")
    _finish(r, Turn.DONE)
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_PASS and d.summary == "all green"


def test_drill_prompt_reports_with_the_login_canopy_gives_the_agent(django_user_model):
    """Never a login read out of a file (the stored one works from anywhere it is copied to),
    and never the person's whose machine it is."""
    _drilled(django_user_model)
    prompt = Turn.objects.get(origin=Turn.ORIGIN_API).prompt
    assert "canopy agent token --slug hal" in prompt
    assert ".env" not in prompt and "workbench-token" not in prompt and "CANOPY_TOKEN" not in prompt


def test_the_signed_report_link_lets_any_login_report_that_run_and_only_that_run(django_user_model):
    """An agent reports through its run's signed link, whichever canopy login it
    happens to hold. A login not linked to
    its agent row must not be 404'd, or a passing check reads as a dead box."""
    import re

    owner = django_user_model.objects.create_user(username="own", email="own@dimagi.com", password="x")
    stranger = django_user_model.objects.create_user(username="echo-login", email="echo@x.org", password="x")
    r = Runner.objects.create(name="box", kind=Runner.CLOUD, capabilities={}, owner=owner,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="echo7", name="Echo", workspace=a_workspace())
    [drill] = harness_drills.start_drill(r, [a])
    link = re.search(r'-X POST "([^"]+)"', drill.turn.prompt).group(1)
    path, query = link.split("/api/harness/", 1)[1].split("?", 1)

    c = Client()
    c.force_login(stranger)
    body = {"outcome": "pass", "summary": "ok"}
    # Without the link, a login that is neither the agent's nor the owner's: 404.
    assert c.post(f"/api/harness/{path}", body, content_type="application/json").status_code == 404
    # A tampered link: still 404.
    assert c.post(f"/api/harness/{path}?t=x{query[2:]}", body,
                  content_type="application/json").status_code == 404
    # The run's own link: accepted.
    ok = c.post(f"/api/harness/{path}?{query}", body, content_type="application/json")
    assert ok.status_code == 200, ok.content
    assert ok.json()["outcome"] == "pass"

    # A NEW run of the same (runner, agent) reuses the row; the old link must not answer it.
    harness_drills.start_drill(r, [a])
    stale = c.post(f"/api/harness/{path}?{query}", body, content_type="application/json")
    assert stale.status_code == 404


# --- whose session a drill is ----------------------------------------------------------


def _drill_session(django_user_model, *, mode="manual", status=Turn.DONE):
    """A drill of an agent on its owner's cloud box, started by that owner, whose agent has
    reported and spoken last: the session as the cloud runner records it."""
    from apps.canopy_sessions.models import Message, RunnerBinding, Session
    from apps.harness.testing import enrolled
    from apps.workspaces.models import WorkspaceMembership

    ws = a_workspace()
    u = django_user_model.objects.create_user(username="boss", email="boss@dimagi.com", password="x")
    WorkspaceMembership.objects.create(user=u, workspace=ws, role=WorkspaceMembership.OWNER)
    r = enrolled(Runner.objects.create(name="cloud", kind=Runner.CLOUD, workspace=ws, owner=u,
                                       last_heartbeat_at=timezone.now(), status=Runner.ONLINE))
    a = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=u)
    [drill] = harness_drills.start_drill(r, [a], started_by=u)
    s = Session.objects.create(workspace=ws, agent=a, origin=Session.ORIGIN_RUNNER, title="READINESS CHECK")
    RunnerBinding.objects.create(session=s, runner=r, session_key="k", thread_key=str(s.id))
    Message.objects.create(session=s, role=Message.ASSISTANT, plaintext="Everything passed.", turn_index=1)
    Turn.objects.filter(pk=drill.turn_id).update(status=status, turn_mode=mode, canopy_session=s, claimed_by=r,
                                                 finished_at=timezone.now())
    client = Client()
    client.force_login(u)
    return u, s, client


def _listed(client, session):
    rows = client.get("/api/canopy-sessions/?state=active&reply=true").json()
    return next(row for row in rows if row["id"] == str(session.pk))


@pytest.mark.parametrize(("status", "running"), [
    (Turn.RUNNING, True), (Turn.DONE, False), (Turn.FAILED, False)])
def test_a_drill_is_neither_started_by_nor_waiting_on_whoever_pressed_the_button(
        django_user_model, status, running):
    # Manual mode, on the presser's own box: housekeeping leaves it open, so only these
    # two rules keep it off their feed.
    _, session, client = _drill_session(django_user_model, status=status)
    row = _listed(client, session)
    assert row["started_by_you"] is False
    assert (row["attention"]["move"], row["attention"]["why"]) == ("done", "readiness check")
    assert row["attention"]["running"] is running
    assert row["feed_status"] == ""


def test_a_person_who_writes_in_a_drills_session_gets_its_answer(django_user_model):
    u, session, client = _drill_session(django_user_model)
    Turn.objects.create(workspace=session.workspace, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        prompt="why?", status=Turn.DONE, turn_mode="manual", idempotency_key="chat:1",
                        chat_session=session, initiator_kind="user", initiator_user=u,
                        finished_at=timezone.now())
    row = _listed(client, session)
    assert row["attention"]["move"] == "yours" and row["feed_status"] == "waiting"
