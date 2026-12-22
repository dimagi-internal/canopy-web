"""Pulse: weeks, the facts it counts, every measure's arithmetic, and who sees which lens.

The rule under test throughout: a lens the viewer may not see is never counted for them, and every
number comes from the analytics fact log alone.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from apps.agents import services as agent_services
from apps.agents.models import Agent, AgentTask
from apps.brain import facts, findings
from apps.brain.models import BrainOutput
from apps.events import activity
from apps.events.models import Activity
from apps.pulse import measures, weeks
from apps.pulse.counts import count
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db
User = get_user_model()

# A Thursday afternoon, three days into its week.
NOW = dt.datetime(2026, 12, 17, 15, 0, tzinfo=dt.UTC)


def _user(email):
    return User.objects.create(username=email, email=email)


def _get(user, path):
    c = Client()
    c.force_login(user)
    return c.get(path)


def _at(days_ago: int, hour: int = 12) -> dt.datetime:
    return (NOW - dt.timedelta(days=days_ago)).replace(hour=hour)


@pytest.fixture
def org():
    ceo, staff, viewer, builder, outsider = (_user(e) for e in (
        "ceo@x.org", "staff@x.org", "viewer@x.org", "b@x.org", "out@y.org"))
    root = Workspace.objects.create(slug="acme", display_name="Acme", created_by=ceo)
    child = Workspace.objects.create(slug="acme-lab", display_name="Lab", created_by=ceo, parent=root)
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=outsider)
    WorkspaceMembership.objects.create(workspace=root, user=ceo, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(workspace=root, user=staff, role=WorkspaceMembership.EDITOR)
    WorkspaceMembership.objects.create(workspace=root, user=viewer, role=WorkspaceMembership.VIEWER)
    WorkspaceMembership.objects.create(workspace=child, user=builder, role=WorkspaceMembership.EDITOR)
    WorkspaceMembership.objects.create(workspace=other, user=outsider, role=WorkspaceMembership.OWNER)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=child, owner=builder)
    eva = Agent.objects.create(slug="eva", name="Eva", workspace=root, owner=ceo)
    return {"ceo": ceo, "staff": staff, "viewer": viewer, "builder": builder, "outsider": outsider,
            "root": root, "child": child, "other": other, "hal": hal, "eva": eva}


def _fact(kind, ws, *, at, actor=None, agent=None, actor_kind="", meta=None, ref=""):
    return activity.emit(kind, workspace=ws, actor=actor, agent=agent, actor_kind=actor_kind, at=at,
                         meta=meta or {}, ref=ref)


# ---- weeks ---------------------------------------------------------------------------------------------

def test_weeks_run_monday_to_monday_oldest_first_and_only_the_current_one_is_partial():
    shown = weeks.recent(3, now=NOW)
    assert [w.key for w in shown] == ["2026-11-30", "2026-12-07", "2026-12-14"]
    assert [w.partial for w in shown] == [False, False, True]
    assert shown[-1].end == dt.datetime(2026, 12, 21, tzinfo=dt.UTC)
    assert weeks.week_key(dt.datetime(2026, 12, 13, 23, 59, tzinfo=dt.UTC)) == "2026-12-07"
    assert len(weeks.recent(999, now=NOW)) == weeks.MAX_WEEKS and len(weeks.recent(0, now=NOW)) == 1


# ---- the facts Pulse counts, from their one writer each ---------------------------------------------------

def test_a_task_marked_done_is_one_fact_and_done_again_after_reopening_is_another(org):
    [task] = agent_services.create_tasks(org["hal"], [{"title": "Ship the release"}])
    agent_services.patch_task(task, {"status": AgentTask.DONE}, by_user=org["builder"])
    agent_services.patch_task(task, {"status": AgentTask.TODO}, by_user=org["builder"])
    agent_services.patch_task(task, {"status": AgentTask.DONE}, by_agent=org["hal"])
    facts = list(Activity.objects.filter(kind=activity.TASK_DONE).order_by("at"))
    assert len(facts) == 2
    assert facts[0].actor == org["builder"] and facts[0].agent_slug == "hal" and facts[0].workspace_id == "acme-lab"
    assert facts[1].actor is None and facts[1].actor_kind == Activity.AGENT
    assert facts[1].meta == {"task": task.pk, "by_agent": "hal"}


def test_a_finding_is_raised_once_and_decided_once_with_its_age_and_never_its_words():
    w = brain_world()
    out = BrainOutput.objects.create(capability=w["sys"], kind=findings.FINDING, workspace=w["ws"],
                                     subject_type="system", subject="acme", title="Secret words",
                                     body={"type": "friction", "what_happened": "secret"})
    facts.raised(out)
    BrainOutput.objects.filter(pk=out.pk).update(created_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=4))
    out.refresh_from_db()
    findings.set_status(out, findings.ACCEPTED, by=w["owner"])
    findings.set_status(out, findings.DONE, by=w["owner"])        # not a first decision: no second fact
    raised = Activity.objects.get(kind=activity.BRAIN_FINDING_RAISED)
    decided = Activity.objects.get(kind=activity.BRAIN_FINDING_DECIDED)
    assert raised.meta == {"learner": "sys", "purpose": "system", "type": "friction"}
    assert decided.meta == {"learner": "sys", "purpose": "system", "type": "friction", "to": "accepted", "age_days": 4}
    assert "secret" not in str(raised.meta) + str(decided.meta)


# ---- the arithmetic --------------------------------------------------------------------------------------

def test_people_measures_count_habits_returns_and_first_timers(org):
    ceo, staff, viewer = org["ceo"], org["staff"], org["viewer"]
    for d in (0, 1, 2):                                   # this week, three days: a regular
        _fact(activity.CHAT_MESSAGE, "acme", at=_at(d), actor=ceo)
    _fact(activity.CHAT_MESSAGE, "acme", at=_at(8), actor=ceo)        # last week too: came back
    _fact(activity.CHAT_MESSAGE, "acme", at=_at(1), actor=staff)      # first ever: new
    _fact(activity.CHAT_MESSAGE, "acme", at=_at(40), actor=viewer)    # long ago only
    counts = count(["acme"], weeks.recent(3, now=NOW))
    this, last = counts["2026-12-14"], counts["2026-12-07"]
    m = measures.BY_KEY
    assert m["people_active"].value(this, last) == 2
    assert m["people_regular"].value(this, last) == 1
    assert m["people_returning"].value(this, last) == 1
    assert m["people_new"].value(this, last) == 1
    assert m["people_new"].value(last, None) == 1                     # ceo was new last week, not again this week
    assert m["people_returning"].value(this, None) is None


def test_turn_measures_reliability_autonomy_and_concentration(org):
    ceo, staff, eva = org["ceo"], org["staff"], org["eva"]
    for i in range(3):
        _fact(activity.TURN_ENQUEUED, "acme", at=_at(1), actor=ceo, agent=eva)
    _fact(activity.TURN_ENQUEUED, "acme", at=_at(1), actor=staff, agent=eva)
    _fact(activity.TURN_ENQUEUED, "acme", at=_at(1), actor_kind=Activity.SYSTEM, agent=eva)
    for status in ("done", "done", "done", "failed", "cancelled"):
        _fact(activity.TURN_FINISHED, "acme", at=_at(1), actor=ceo, agent=eva, meta={"status": status})
    this = count(["acme"], weeks.recent(1, now=NOW))["2026-12-14"]
    m = measures.BY_KEY
    assert m["runs"].value(this, None) == 5
    assert m["unattended_pct"].value(this, None) == 20.0
    assert m["failed_pct"].value(this, None) == 25.0                 # a cancelled turn is a stop, not a failure
    assert m["top_person_pct"].value(this, None) == 75.0
    assert m["agents_shared"].value(this, None) == 1


def test_the_learning_loop_and_tasks(org):
    for _ in range(3):
        _fact(activity.BRAIN_FINDING_RAISED, "acme", at=_at(1))
    _fact(activity.BRAIN_FINDING_RAISED, "acme", at=_at(1), meta={"came_back": True})
    for age in (1, 3, 10):
        _fact(activity.BRAIN_FINDING_DECIDED, "acme", at=_at(1), meta={"age_days": age})
    _fact(activity.TASK_DONE, "acme", at=_at(2), agent=org["eva"])
    this = count(["acme"], weeks.recent(1, now=NOW))["2026-12-14"]
    m = measures.BY_KEY
    assert (m["findings_raised"].value(this, None), m["findings_decided"].value(this, None)) == (4, 3)
    assert m["decision_days"].value(this, None) == 3
    assert m["findings_came_back"].value(this, None) == 1
    assert m["tasks_done"].value(this, None) == 1


def test_counting_costs_the_same_queries_however_many_people_and_weeks(org):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def queries(people: int, n_weeks: int) -> int:
        Activity.objects.all().delete()
        for i in range(people):
            u = _user(f"p{n_weeks}-{i}@x.org")
            _fact(activity.CHAT_MESSAGE, "acme", at=_at(i % 20), actor=u, agent=org["eva"])
            _fact(activity.BRAIN_FINDING_RAISED, "acme", at=_at(i % 20), ref=f"brain-output:{1000 + i}")
        with CaptureQueriesContext(connection) as ctx:
            count(["acme", "acme-lab"], weeks.recent(n_weeks, now=NOW))
        return len(ctx.captured_queries)

    assert queries(1, 2) == queries(30, 8) <= 12


# ---- who sees what ------------------------------------------------------------------------------------------

def _lens_keys(body):
    return [lens["key"] for lens in body["lenses"]]


def test_a_member_sees_adoption_and_their_own_numbers_but_not_the_platform(org):
    r = _get(org["viewer"], "/api/w/acme/workspaces/acme/pulse?weeks=4")
    assert r.status_code == 200, r.content
    body = r.json()
    assert _lens_keys(body) == ["org", "you"] and body["tables"] is None
    assert len(body["weeks"]) == 4 and body["weeks"][-1]["partial"] is True
    assert body["scope"] == {"workspaces": 1, "admin_workspaces": 0}    # not a member of the lab below


def test_whoever_runs_it_sees_the_platform_and_the_tables_across_the_tree(org):
    last_week = dt.datetime.now(dt.UTC) - dt.timedelta(days=7)
    _fact(activity.TURN_ENQUEUED, "acme-lab", at=last_week, actor=org["builder"], agent=org["hal"])
    body = _get(org["ceo"], "/api/w/acme/workspaces/acme/pulse").json()
    assert _lens_keys(body) == ["org", "builder", "learning", "you"]
    assert body["scope"] == {"workspaces": 2, "admin_workspaces": 2}
    assert body["tables"]["week"] == body["weeks"][-2]["start"]           # the newest week that is over
    assert [a["agent"] for a in body["tables"]["agents"]] == ["hal"]
    builder = next(lens for lens in body["lenses"] if lens["key"] == "builder")
    runs = next(m for m in builder["measures"] if m["key"] == "runs")
    assert runs["values"][-2] == 1 and runs["better"] == ""


def test_a_member_counts_only_the_workspaces_they_are_in(org):
    _fact(activity.TASK_DONE, "acme-lab", at=dt.datetime.now(dt.UTC), agent=org["hal"])
    def tasks(user):
        body = _get(user, "/api/w/acme/workspaces/acme/pulse").json()
        return next(m["values"][-1] for m in body["lenses"][0]["measures"] if m["key"] == "tasks_done")
    assert tasks(org["staff"]) == 0          # the lab's task is not theirs to count
    assert tasks(org["ceo"]) == 1            # an owner's role carries down the tree


def test_the_you_lens_is_only_the_viewers_own_facts(org):
    now = dt.datetime.now(dt.UTC)
    _fact(activity.CHAT_MESSAGE, "acme", at=now, actor=org["staff"])
    _fact(activity.CHAT_MESSAGE, "acme", at=now, actor=org["ceo"])
    _fact(activity.CHAT_MESSAGE, "acme", at=now, actor=org["ceo"])
    body = _get(org["staff"], "/api/w/acme/workspaces/acme/pulse").json()
    you = next(lens for lens in body["lenses"] if lens["key"] == "you")
    assert next(m["values"][-1] for m in you["measures"] if m["key"] == "you_messages") == 1


def test_a_stranger_is_told_nothing(org):
    assert _get(org["outsider"], "/api/w/acme/workspaces/acme/pulse").status_code == 404


def test_every_organisation_is_for_superusers_only_and_totals_only(org):
    assert _get(org["ceo"], "/api/system/pulse").status_code == 403
    org["outsider"].is_superuser = True
    org["outsider"].save()
    body = _get(org["outsider"], "/api/system/pulse?weeks=2").json()
    orgs = {o["workspace"]: o for o in body["organisations"]}
    assert set(orgs) == {"acme", "other"} and orgs["acme"]["workspaces"] == 2
    assert [lens["key"] for lens in orgs["acme"]["lenses"]] == ["org", "builder", "learning"]
    assert "tables" not in orgs["acme"]


def test_every_measure_is_in_a_lens_and_says_which_way_is_better():
    assert {m.lens for m in measures.MEASURES} == set(measures.LENSES)
    assert len(measures.BY_KEY) == len(measures.MEASURES)
    for m in measures.MEASURES:
        assert m.unit in (measures.COUNT, measures.PERCENT, measures.DAYS, measures.RATIO, measures.NUMBER)
        assert m.better in (measures.UP, measures.DOWN, measures.NEUTRAL)
        assert m.help.endswith(".") and m.label
    for lens in measures.LENSES:
        heads = [m for m in measures.of_lens(lens) if m.headline]
        assert len(heads) == 3, lens.key                    # each lens leads with three, chosen
        assert all(m.better for m in heads), lens.key       # never with activity, which is neither good nor bad


def test_the_backfill_seeds_tasks_done_once_alongside_the_live_facts(org):
    from django.core.management import call_command

    from apps.agents.models import TaskEvent

    [task] = agent_services.create_tasks(org["hal"], [{"title": "Old work"}])
    agent_services.patch_task(task, {"status": AgentTask.DONE}, by_user=org["builder"])
    Activity.objects.filter(kind=activity.TASK_DONE).delete()          # done before the live writer shipped
    agent_services.patch_task(task, {"status": AgentTask.TODO})
    agent_services.patch_task(task, {"status": AgentTask.DONE})        # done since: already a fact
    call_command("backfill_activity", "--days", "30")
    call_command("backfill_activity", "--days", "30")
    done = Activity.objects.filter(kind=activity.TASK_DONE)
    events = TaskEvent.objects.filter(task=task, field="status", new=AgentTask.DONE)
    assert sorted(done.values_list("ref", flat=True)) == sorted(f"task-event:{e.pk}" for e in events)


def test_the_backfill_seeds_findings_raised_and_decided_once():
    from django.core.management import call_command

    w = brain_world()
    out = BrainOutput.objects.create(capability=w["sys"], kind=findings.FINDING, workspace=w["ws"],
                                     subject_type="system", subject="acme", body={"type": "design"},
                                     status=findings.DISMISSED, status_at=dt.datetime.now(dt.UTC))
    call_command("backfill_activity", "--days", "30")
    call_command("backfill_activity", "--days", "30")
    assert Activity.objects.filter(kind=activity.BRAIN_FINDING_RAISED, ref=f"brain-output:{out.pk}").count() == 1
    decided = Activity.objects.get(kind=activity.BRAIN_FINDING_DECIDED)
    assert decided.meta["to"] == "dismissed" and decided.meta["type"] == "design"


def test_the_backfill_reads_only_the_sources_it_is_given(org):
    from django.core.management import CommandError, call_command

    [task] = agent_services.create_tasks(org["hal"], [{"title": "Old work"}])
    agent_services.patch_task(task, {"status": AgentTask.DONE})
    Activity.objects.all().delete()
    call_command("backfill_activity", only="tasks")
    assert set(Activity.objects.values_list("kind", flat=True)) == {activity.TASK_DONE}
    with pytest.raises(CommandError):
        call_command("backfill_activity", only="tasks,nonsense")


def test_the_seeding_migration_does_nothing_on_a_database_with_no_history(monkeypatch):
    import importlib

    from django.apps import apps as live

    seeding = importlib.import_module("apps.pulse.migrations.0001_seed_task_and_finding_facts")
    called = []
    monkeypatch.setattr(seeding, "call_command", lambda *a, **kw: called.append(kw))
    seeding.seed(live, None)
    assert called == []
