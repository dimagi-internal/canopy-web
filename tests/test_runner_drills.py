"""Readiness drills — pinned doctor turns, report callback, per-pair outcomes.
"""
from __future__ import annotations

import pytest
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.common import ticks
from apps.harness import caller_context, caller_tokens, claim, initiator, services
from apps.harness import drills as harness_drills
from apps.harness.models import Runner, RunnerAssignment, RunnerDrill, Turn
from apps.mcp.tools import caller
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


# --- the report ------------------------------------------------------------------------


def _drilled(django_user_model, *, agent_user=None):
    owner = django_user_model.objects.create_user(username="owner", password="x")
    r = Runner.objects.create(name="box", kind=Runner.CLOUD, capabilities={}, owner=owner,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    a = Agent.objects.create(slug="hal", name="Hal", workspace=a_workspace(), user=agent_user)
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0)
    [d] = harness_drills.start_drill(r, [a])
    return owner, r, a, d


def _link(turn) -> str:
    """The path and signed query of a check's report link, as its prompt gives it."""
    import re

    return re.search(r'--report "https?://[^/]+([^"]+)"', turn.prompt).group(1)


def _post(path, *, user=None, **body):
    client = Client()
    if user is not None:
        client.force_login(user)
    return client.post(path, {"outcome": "pass", "summary": "checks ran", **body},
                       content_type="application/json")


def test_an_agent_with_no_canopy_login_reports_with_the_link_alone(django_user_model):
    """The agents without a login are among those a check is most useful for: asked for one
    first, their report was a 401 and the check read as a machine that cannot reach canopy."""
    _, _, _, d = _drilled(django_user_model)
    resp = _post(_link(d.turn))
    assert resp.status_code == 200, resp.content
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_PASS


def test_the_check_is_handed_the_facts_on_its_command_line(django_user_model):
    """An agent with no canopy login of its own cannot ask for them."""
    import json
    import shlex

    _, _, a, d = _drilled(django_user_model)
    Agent.objects.filter(pk=a.pk).update(email="o'hal@dimagi.test")
    [d] = harness_drills.start_drill(d.runner, [Agent.objects.get(pk=a.pk)])
    [line] = [ln for ln in d.turn.prompt.splitlines() if "canopy agent doctor" in ln]
    words = shlex.split(line)
    facts = json.loads(words[words.index("--facts") + 1])
    assert facts["code_host"] == "none" and facts["mail"]["address"] == "o'hal@dimagi.test"


def test_a_login_without_the_link_reports_nothing(django_user_model):
    owner, _, _, d = _drilled(django_user_model)
    assert _post(f"/api/harness/drills/{d.id}/report", user=owner).status_code == 404
    assert _post(f"/api/harness/drills/{d.id}/report").status_code == 404
    d.refresh_from_db()
    assert d.outcome == RunnerDrill.OUTCOME_PENDING


def test_a_check_can_say_the_agent_works_and_what_needs_fixing(django_user_model):
    owner, r, _, d = _drilled(django_user_model)
    checks = [{"name": "GitHub", "level": "problem", "detail": "cannot push", "owner": "agent"}]
    assert _post(_link(d.turn), outcome="warn", checks=checks).status_code == 200
    client = Client()
    client.force_login(owner)
    [row] = client.get(f"/api/harness/runners/{r.id}/drills").json()
    assert row["outcome"] == "warn" and row["checks"] == checks
    # The next check starts clean.
    [again] = harness_drills.start_drill(r, [d.agent])
    again.refresh_from_db()
    assert again.checks == []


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


def test_the_prompt_says_what_the_agent_is_made_of(django_user_model):
    """Said by canopy, so the check does not go looking for what the agent never had."""
    from apps.agents.facts import facts_of
    from apps.harness.drills import drill_facts

    agent = Agent.objects.create(slug="advisor", name="Advisor", workspace=a_workspace(),
                                 source=Agent.STORED)
    said = drill_facts(facts_of(agent))
    assert "you need no GitHub access" in said and "you need no mailbox" in said
    agent = Agent.objects.create(slug="coder", name="Coder", workspace=a_workspace(),
                                 repo_url="https://github.com/org/coder")
    assert "on GitHub (org/coder)" in drill_facts(facts_of(agent))


def test_the_link_reports_its_own_run_and_no_other(django_user_model):
    _, r, a, d = _drilled(django_user_model)
    link = _link(d.turn)
    path, token = link.split("?t=")
    assert _post(f"{path}?t=x{token}").status_code == 404
    assert _post(link).status_code == 200
    # A NEW run of the same (runner, agent) reuses the row; the old link must not answer it.
    harness_drills.start_drill(r, [a])
    assert _post(link).status_code == 404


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


SENSITIVE = {"capabilities": {"data": {
    "sites": ["connect-labs"], "data": "sensitive", "entry": "/data:answer",
    "tools": ["Read", "ToolSearch", "mcp__*canopy-web__who_is_asking"]}}}


def _sensitive_box(django_user_model, *, interface=SENSITIVE, version="2.1.358"):
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="zdr", kind=Runner.CLOUD, capabilities={"data_mode": "sensitive_data"}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE,
                              health={"checks": [{"name": "claude.version", "status": "ok",
                                                  "detail": f"Claude Code {version}"}]})
    a = Agent.objects.create(slug="data", name="Data", workspace=a_workspace(), owner=u, interface=interface)
    RunnerAssignment.objects.create(agent=a, runner=r, rank=0, enabled=True)
    c = Client()
    c.force_login(u)
    return r, a, c


def _answer(turn, note):
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING)
    turn.refresh_from_db()
    services.finish_turn(turn, status=Turn.DONE, result_note=note)
    return RunnerDrill.objects.get(turn=turn)


def test_a_sensitive_box_has_nothing_to_check_on_an_agent_with_no_sensitive_entry(django_user_model):
    r, _a, c = _sensitive_box(django_user_model, interface={})
    got = c.post(f"/api/harness/runners/{r.pk}/drill", data={}, content_type="application/json")
    assert got.status_code == 422 and "sensitive data" in got.content.decode()
    assert not RunnerDrill.objects.exists() and not Turn.objects.exists()


def test_a_sensitive_box_is_checked_locked_down_on_made_up_data(django_user_model):
    r, _a, c = _sensitive_box(django_user_model)
    got = c.post(f"/api/harness/runners/{r.pk}/drill", data={}, content_type="application/json")
    assert got.status_code == 200, got.content
    turn = Turn.objects.get()
    assert turn.capability == "data" and turn.pinned_runner == r and str(turn.pk) in turn.prompt
    # The box runs the prompt, not the profile's entry command; nothing else of the lock moves.
    env = caller_context.build(turn)
    assert env["profile"] == "confined" and env["capability"]["entry"] is None
    assert set(SENSITIVE["capabilities"]["data"]["tools"]) <= set(env["capability"]["tools"])
    assert "readiness_check" not in env             # so an answer proves the connection to canopy


def _own_token(turn) -> dict:
    """What the token made for `turn` says of itself."""
    return {"token_id": caller_tokens.resolve(caller_tokens.mint(turn)).token_id}


def test_its_figures_come_over_canopys_own_connection_and_only_to_a_check(django_user_model):
    r, a, _c = _sensitive_box(django_user_model)
    (drill,) = harness_drills.start_drill(r, [a])
    env = caller._envelope_for_caller_token(str(drill.turn_id), _own_token(drill.turn))
    assert env["readiness_check"] == harness_drills.sample(drill.turn)
    real, _ = services.enqueue_turn(agent=a, origin=Turn.ORIGIN_API, idempotency_key="drill:mine", prompt="q",
                                    capability="data", initiator=initiator.system(via="schedule", accountable=r.owner))
    assert real.capability == "data"
    env = caller._envelope_for_caller_token(str(real.pk), _own_token(real))
    assert "readiness_check" not in env and env["capability"]["entry"] == "/data:answer"


@pytest.mark.parametrize("answer, outcome, said", [
    ("All read.\n\n**CHECK {total}**", "pass", "on Claude Code 2.1.358"),
    ("CHECK 1", "fail", "wrong answer"),
    ("who_is_asking is not available to me", "fail", "gave no answer to the made-up question — the agent said: who_is"),
    ("", "fail", "gave no answer"),
])
def test_only_the_right_total_passes(django_user_model, answer, outcome, said):
    r, a, _c = _sensitive_box(django_user_model)
    (drill,) = harness_drills.start_drill(r, [a])
    total = sum(v["minutes"] for v in harness_drills.sample(drill.turn)["visits"] if v["status"] == "done")
    drill = _answer(drill.turn, answer.format(total=total))
    assert drill.outcome == outcome and said in drill.summary and drill.finished_at


def test_a_sensitive_box_is_checked_once_on_each_claude_code(django_user_model):
    r, _a, _c = _sensitive_box(django_user_model)

    def tick(version):
        Runner.objects.filter(pk=r.pk).update(health={
            "checks": [{"name": "claude.version", "status": "ok", "detail": f"Claude Code {version}"}]})
        ticks.jobs()["harness.check_updated_runners"].fn()
        return harness_drills.drill_turns().count()

    assert [tick("2.1.358"), tick("2.1.358"), tick("2.1.360"), tick("2.1.360")] == [1, 1, 2, 2]
    drill = _answer(RunnerDrill.objects.get().turn, "no")
    assert drill.outcome == "fail" and tick("2.1.360") == 2
    RunnerDrill.objects.update(finished_at=timezone.now() - harness_drills.SAMPLE_RETRY)   # tried again later
    assert tick("2.1.360") == 3
    Runner.objects.update(paused=True)
    assert tick("2.1.361") == 3
    Runner.objects.update(paused=False)
    r.only_agents.set([Agent.objects.create(slug="other", name="Other", workspace=a_workspace())])
    assert tick("2.1.361") == 3                              # dedicated to someone else
    r.only_agents.clear()
    Runner.objects.update(capabilities={})                   # an ordinary machine
    assert tick("2.1.361") == 3


def test_a_box_runs_a_few_checks_at_a_time_and_its_other_work_does_not_wait(django_user_model):
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="s", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    n = harness_drills.DRILLS_AT_ONCE
    agents = [Agent.objects.create(slug=f"a{i}", name=f"a{i}", workspace=a_workspace()) for i in range(n + 2)]
    harness_drills.start_drill(r, agents[:-1])
    queued = list(Turn.objects.filter(status=Turn.QUEUED).order_by("created_at"))
    assert harness_drills.hold_back_drills(r, queued) == queued
    Turn.objects.filter(pk__in=[t.pk for t in queued[:n]]).update(status=Turn.RUNNING, claimed_by=r)

    other, _ = services.enqueue_turn(agent=agents[-1], origin=Turn.ORIGIN_API, idempotency_key="w", prompt="hi",
                                     pinned_runner=r)
    assert harness_drills.hold_back_drills(r, [queued[n], other]) == [other]
    Turn.objects.filter(pk=queued[0].pk).update(status=Turn.DONE)
    assert harness_drills.hold_back_drills(r, [queued[n], other]) == [queued[n], other]


def test_the_checks_command_names_no_secret(django_user_model):
    # An agent's own rules may block any command that names one of its secrets.
    u = django_user_model.objects.create_user(username="o", password="x")
    r = Runner.objects.create(name="s", kind=Runner.EMDASH, capabilities={}, owner=u,
                              last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    has, none = (Agent.objects.create(slug=s, name=s, workspace=a_workspace(), runtime_secrets=names)
                 for s, names in (("has", ["LABS_TOKEN"]), ("none", [])))
    harness_drills.start_drill(r, [has, none])
    command = {t.agent.slug: next(line for line in t.prompt.splitlines() if "--facts" in line)
               for t in Turn.objects.select_related("agent")}
    assert "LABS_TOKEN" not in command["has"] and '"secrets"' not in command["has"]
    assert '"secrets": []' in command["none"]


def test_a_secret_in_a_checks_text_is_not_stored(django_user_model):
    """A check may quote what a script printed, and the report is read by everyone who runs the box."""
    _, _, _, d = _drilled(django_user_model)
    secret = "ghp_" + "a1B2" * 9
    checks = [{"name": "Its scripts", "level": "problem", "detail": f"401 for {secret}", "fix": f"API_TOKEN={secret}"}]
    assert _post(_link(d.turn), outcome="warn", summary=f"failed with {secret}", checks=checks).status_code == 200
    d.refresh_from_db()
    assert secret not in d.summary + str(d.checks) and d.checks[0]["name"] == "Its scripts"
    assert d.checks[0]["detail"].startswith("401 for ")
