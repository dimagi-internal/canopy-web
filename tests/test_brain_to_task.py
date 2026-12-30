"""Something learned about a project becomes a task there (`brain.to_task`), and no more of it than that."""
from __future__ import annotations

import pytest

from apps.agents import services
from apps.agents.models import AgentProject, AgentTask
from apps.brain import to_task
from apps.brain.models import BrainOutput
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world

pytestmark = pytest.mark.django_db


@pytest.fixture()
def w():
    out = brain_world()
    out["project"] = AgentProject.objects.create(workspace=out["ws"], name="Supply", handle="supply",
                                                 status=AgentProject.ACTIVE, owner_user=out["owner"])
    out["finding"] = BrainOutput.objects.create(
        capability=out["proj"], kind="task", workspace=out["ws"], subject_type="project",
        subject=str(out["project"].pk), title="Agree one pass rule",
        body={"summary": "Two rates are shown.", "next_steps": ["Read the registry", "Write the rule down"],
              "done_when": "Both pages show one rate"})
    return out


def _add(w, who="owner", out=None):
    return _as(w[who]).post(f"/api/w/acme/brain/outputs/{(out or w['finding']).pk}/task")


def test_it_becomes_one_task_with_its_title_and_the_way_back(w):
    got = _add(w).json()
    task = AgentTask.objects.get(key=got["task"]["key"])
    assert (task.project, task.title, task.status) == (w["project"], "Agree one pass rule", AgentTask.TODO)
    assert f"/w/acme/projects/supply/learning?finding={w['finding'].pk}" in task.notes
    # the rest of what learning saw stays where only its readers see it
    assert not any(words in f"{task.notes}{task.next_action}{task.done_when}"
                   for words in ("Two rates", "Read the registry", "Both pages"))
    out = got["output"]
    assert (out["status"], out["task"]["key"], out["may_add_task"]) == ("accepted", task.key, False)
    assert _add(w).json()["task"]["key"] == task.key and AgentTask.objects.count() == 1


def test_the_list_offers_it_until_it_is_a_task(w):
    def row():
        return _as(w["owner"]).get("/api/w/acme/brain/outputs/").json()[0]
    assert (row()["may_add_task"], row()["task"]) == (True, None)
    _add(w)
    assert row()["may_add_task"] is False and row()["task"]["category"] == "unstarted"


@pytest.mark.parametrize("ended", [AgentTask.DONE, AgentTask.DECLINED])
def test_the_end_of_the_task_decides_nothing_about_the_finding(w, ended, django_capture_on_commit_callbacks):
    key = _add(w).json()["task"]["key"]
    task = AgentTask.objects.get(key=key)
    task.status = ended
    with django_capture_on_commit_callbacks(execute=True):
        task.save()
    w["finding"].refresh_from_db()
    assert w["finding"].status == "accepted"
    row = _as(w["owner"]).get(f"/api/w/acme/brain/outputs/{w['finding'].pk}").json()
    assert row["task"]["status"] == ended and row["may_set_status"]


def test_a_task_moved_to_another_project_no_longer_stands_for_it(w):
    key = _add(w).json()["task"]["key"]
    other = AgentProject.objects.create(workspace=w["ws"], name="Other", handle="other", status=AgentProject.ACTIVE)
    AgentTask.objects.filter(key=key).update(project=other)
    r = _add(w)
    assert r.status_code == 422 and key not in r.text
    row = _as(w["owner"]).get(f"/api/w/acme/brain/outputs/{w['finding'].pk}").json()
    assert (row["task"], row["may_add_task"]) == (None, False)


def test_a_task_that_names_a_finding_is_not_its_task(w):
    [forged] = services.create_tasks(None, [{
        "title": "x", "project": "acme/supply", "idempotency_key": f"brain-output:{w['finding'].pk}",
        "origin_ref": {"brain_output": w["finding"].pk}}], workspace="acme", by_user=w["owner"])
    assert _add(w).json()["task"]["key"] != forged.key


@pytest.mark.parametrize("some_left", [False, True])
def test_words_taken_back_leave_the_task_too(w, some_left):
    from types import SimpleNamespace

    from apps.brain import cascade
    key = _add(w).json()["task"]["key"]
    cascade._apply_output(w["finding"], [(SimpleNamespace(source=None), "removed")], 2 if some_left else 1)
    assert AgentTask.objects.get(key=key).title == to_task.TAKEN_BACK


@pytest.mark.parametrize(("titles", "left"), [
    (["One rule by Friday"], "One rule by Friday"),
    (["One rule by Friday", "Agree one pass rule"], to_task.TAKEN_BACK),
    (["One rule by Friday", "Agree one pass rule", "Ours"], "Ours"),
])
def test_a_title_somebody_wrote_is_theirs_and_the_learned_one_leaves_the_history(w, titles, left):

    from apps.brain import cascade
    key = _add(w).json()["task"]["key"]
    for title in titles:
        r = _as(w["owner"]).patch(f"/api/w/acme/tasks/{key}/", {"title": title}, content_type="application/json")
        assert r.status_code == 200
    task = AgentTask.objects.get(key=key)
    repeated = services.create_tasks(None, [{"title": "Agree one pass rule"}], workspace="acme", by_user=w["owner"])[0]
    AgentTask.objects.filter(pk=repeated.pk).update(template=task)
    cascade.withdraw(BrainOutput.objects.filter(pk=w["finding"].pk))
    task.refresh_from_db()
    repeated.refresh_from_db()
    assert (task.title, repeated.title) == (left, to_task.TAKEN_BACK)
    assert "Agree one pass rule" not in "".join(f"{e.old}{e.new}" for e in task.events.all())


@pytest.mark.parametrize("change", [{"kind": "update_draft"}, {"status": "dismissed"}])
def test_nothing_to_do_is_no_task(w, change):
    BrainOutput.objects.filter(pk=w["finding"].pk).update(**change)
    assert _add(w).status_code == 422 and not AgentTask.objects.exists()


def test_what_is_kept_to_the_project_s_people_does_not_reach_a_list_everyone_reads(w):
    AgentProject.objects.filter(pk=w["project"].pk).update(learning_people_only=True)
    r = _add(w)
    assert r.status_code == 422 and not AgentTask.objects.exists()
    rows = _as(w["owner"]).get("/api/w/acme/brain/outputs/").json()
    assert [o["may_add_task"] for o in rows] == [False]


def test_only_who_acts_for_the_project_adds_it(w):
    from tests.fixtures.brain_world import user
    w["stranger"] = user("stranger")
    assert _add(w, "stranger").status_code == 404 and not AgentTask.objects.exists()


def test_one_project_s_findings_are_its_own_and_those_of_the_groups_it_is_in(w):
    from apps.brain.models import LearningGroup, LearningGroupMember
    other = AgentProject.objects.create(workspace=w["ws"], name="Other", handle="other", status=AgentProject.ACTIVE,
                                        owner_user=w["owner"])
    group = LearningGroup.objects.create(workspace=w["ws"], handle="both", name="Both")
    for p in (w["project"], other):
        LearningGroupMember.objects.create(group=group, project=p)

    def make(subject_type, subject, title):
        BrainOutput.objects.create(capability=w["proj"], kind="task", workspace=w["ws"], subject_type=subject_type,
                                   subject=str(subject.pk), title=title)
    make("project", other, "Only the other's")
    make("group", group, "Spans both")

    def titles(address):
        r = _as(w["owner"]).get(f"/api/w/acme/brain/outputs/?project={address}")
        return r.status_code, sorted(o["title"] for o in r.json()) if r.status_code == 200 else None
    assert titles("acme/supply") == (200, ["Agree one pass rule", "Spans both"])
    LearningGroupMember.objects.filter(project=w["project"]).update(left_at=group.created_at)
    assert titles("acme/supply") == (200, ["Agree one pass rule"])
    assert titles("acme/nowhere") == (422, None) and titles("supply") == (422, None)


def test_a_project_s_sessions_say_which_are_yours_to_sort(w):
    from apps.brain import associate, sources
    from apps.canopy_sessions.models import Session
    for who in ("owner", "alice"):
        s = Session.objects.create(workspace=w["ws"], created_by=w[who], origin=Session.ORIGIN_WEB, title=who)
        associate.put(sources.for_session(s), w["project"], how="signals", tier="candidate")
    rows = _as(w["owner"]).get("/api/brain/workspaces/acme/projects/supply/sessions/?tiers=candidate").json()
    assert {r["title"]: r["yours"] for r in rows}.get("owner") is True
    assert all(not r["yours"] for r in rows if r["title"] != "owner")


def test_a_retried_create_never_hands_back_a_task_of_a_workspace_the_caller_cannot_work_in(w):
    """An ordinary task's key, guessed from another workspace: refused, and nothing of the task is said."""
    from apps.workspaces.models import Workspace, WorkspaceMembership
    from tests.fixtures.brain_world import user
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=(outsider := user("outsider")))
    WorkspaceMembership.objects.create(workspace=elsewhere, user=outsider, role=WorkspaceMembership.EDITOR)
    body = {"title": "Ours alone", "idempotency_key": "guessable-1"}
    [task] = services.create_tasks(None, [body], workspace="acme", by_user=w["owner"])
    with pytest.raises(ValueError, match="already used") as refused:
        services.create_tasks(None, [{"title": "y", "idempotency_key": "guessable-1"}],
                              workspace="elsewhere", by_user=outsider)
    assert task.title not in str(refused.value) and task.key not in str(refused.value)
    assert services.create_tasks(None, [body], workspace="acme", by_user=w["owner"]) == [task]  # a retry
