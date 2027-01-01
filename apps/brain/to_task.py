"""A project finding taken onto the project's own task list.

What learning finds about a project (a next step, a risk, an idea) is worth nothing until it is somewhere the project's
people work, so a finding can become ONE task there. The link is the finding's own (`BrainOutput.task`), made here and
nowhere else: nothing a caller writes on a task can claim a finding. The task carries only the finding's title and the
way back to it, since a project's tasks are read by more people than its learning is (anyone it is shared with, and
everyone still if its learning is later kept to its people: filing is the act of somebody who could type it there); and when what the finding came
from is taken back, `taken_back` takes that title off the task too. How the task ends decides nothing about the finding:
whoever may act on the finding says so, by the one rule for that (`findings.actor_may_set`)."""
from __future__ import annotations

from django.db import transaction
from django.db.models import Q

from apps.agents import services
from apps.agents.models import AgentProject, AgentTask, TaskEvent
from apps.agents.services.projects import task_read_q
from apps.contacts.people import agent_of_login
from apps.workspaces import permissions as perms

from . import findings, needs, places
from .models import PROJECT, BrainOutput

_TITLE = 300
TAKEN_BACK = "Taken back: a conversation this came from was removed"


class NotATaskError(ValueError):
    """Why a finding cannot go on a task list, in words for the person."""


def fits(out: BrainOutput) -> bool:
    """Whether `out` is something to do about a project, rather than to read or about canopy."""
    return out.capability.purpose_class == PROJECT and out.kind not in needs.READING


def lists_of(rows) -> dict[int, AgentProject]:
    """The project whose task list each of `rows` can go on, by the finding's id: the one it is to be fixed in (`places.homes`), else
    the one it is about. None for one on the list of something that is no project (a product, an agent), one about no
    single project, one whose project left its workspace, or one whose project keeps its learning to its people."""
    rows = [o for o in rows if fits(o)]
    home = places.homes(rows)
    about = {o.pk: _list_of(o, home) for o in rows}
    about = {pk: p for pk, p in about.items() if p is not None}
    if not about:
        return {}
    held = {p.pk: p for p in AgentProject.objects.filter(
        pk__in=set(about.values()), visibility=AgentProject.WORKSPACE, learning_people_only=False)}
    return {o.pk: held[about[o.pk]] for o in rows
            if about.get(o.pk) in held and held[about[o.pk]].workspace_id == o.workspace_id}


def _list_of(out: BrainOutput, home: dict) -> int | None:
    at = home.get(out.pk)
    if at is None:
        return out.subject_project_id
    return at.project.pk if at.project is not None else None


def shown(task: AgentTask) -> dict:
    return {"key": task.key, "url": f"/w/{task.workspace_id}/tasks/{task.key}", "status": task.status,
            "category": task.category}


@transaction.atomic
def file(out: BrainOutput, *, by, acting: dict | None = None) -> AgentTask:
    """`out` as a task of its project, and `out` taken up; the task it already has, if it has one."""
    out = findings._locked(out)                 # words a removal takes out meanwhile are never copied back
    project = lists_of([out]).get(out.pk)
    if project is None:
        raise NotATaskError("only a next step, a risk or an idea about one project goes on its task list, and none "
                            "where the project keeps what is learned to its people")
    if not perms.can(by, project.workspace_id, perms.AGENT_WORK):
        raise PermissionError("adding a task needs the editor role in the project's workspace")
    if out.task_id is not None:
        if out.task.project_id == project.pk and out.task.workspace_id == project.workspace_id:
            return out.task
        raise NotATaskError("it is already a task, which has since moved to another project")
    if out.state != BrainOutput.ACTIVE or out.status not in findings.FOLDS_INTO:
        raise NotATaskError("it is closed: open it again first")
    [task] = services.create_tasks(None, [{
        "title": out.title[:_TITLE] or "Something Canopy Brain found", "project": project.address,
        "status": AgentTask.TODO, "origin": "api", "source": "Canopy Brain",
        "notes": f"[What Canopy Brain found](/w/{project.workspace_id}/projects/{project.handle}/learning"
                 f"?finding={out.pk}), with why and the next steps, for whoever may read it.",
    }], workspace=project.workspace_id, by_user=by, own_login=agent_of_login(by))
    BrainOutput.objects.filter(pk=out.pk).update(task=task)
    if out.status == findings.OPEN:
        findings.set_status(out, findings.ACCEPTED, by=by, acting=acting, why="On the project's task list")
    return task


def tasks_of(user, rows) -> dict[int, dict]:
    """The task each of `rows` became, by the finding's id: only one `user` may read, still in the project it is
    about or is to be fixed in."""
    about = {o.task_id: o for o in rows if o.task_id is not None}
    if not about:
        return {}
    home = places.homes(about.values())
    held = {task: {o.subject_project_id, _list_of(o, home)} - {None} for task, o in about.items()}
    return {about[t.pk].pk: shown(t) for t in AgentTask.objects.filter(task_read_q(user), pk__in=about)
            if t.project_id in held[t.pk] and t.workspace_id == about[t.pk].workspace_id}


def taken_back(output_ids) -> None:
    """The words of these findings are gone: off their tasks as well, those tasks' history and the ones repeated from
    them. A title somebody wrote since is theirs and stays. (A turn already started from the task keeps its prompt, as
    any task's does.)"""
    filed = BrainOutput.objects.filter(pk__in=output_ids, task__isnull=False).values_list("task_id", flat=True)
    for task in AgentTask.objects.select_for_update().filter(pk__in=list(filed)):
        titles = TaskEvent.objects.filter(task=task, field="title").order_by("created_at", "id")
        first = titles.first()
        learned = first.old if first is not None else task.title
        if learned == TAKEN_BACK:
            continue
        copies = AgentTask.objects.filter(Q(pk=task.pk) | Q(template=task))
        history = TaskEvent.objects.filter(task__in=copies.values("pk"), field="title")
        history.filter(old=learned).update(old=TAKEN_BACK)
        history.filter(new=learned).update(new=TAKEN_BACK)
        copies.filter(title=learned).update(title=TAKEN_BACK)
