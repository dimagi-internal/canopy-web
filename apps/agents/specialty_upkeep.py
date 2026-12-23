"""Keeping a specialty good: a suggested change reaches whoever publishes it, and its page
says whether its adopters use it.

* **A draft by someone who may not publish is a task for the lead agent.** The lead works
  from its board, so a draft that only waits on the project page is one nobody reads. One
  open task per specialty: a later draft updates it, and publishing or discarding the draft
  closes it.
* **Use is counted from the MCP call log**, where the projects connection records each
  `open_project` and `project_skill` (`apps/mcp/project_gateway.py`). A guide that is opened
  while its skills are never loaded is the thing to notice: the guide only points at them.

Who may change what is `specialties`. Doc: `docs/architecture/specialties.md`.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.apps import apps as django_apps
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from . import services
from .models import Agent, AgentProject, AgentTask, ProjectFilesRevision

logger = logging.getLogger(__name__)

#: `AgentTask.origin` of a draft's task: set here, never posted.
DRAFT_ORIGIN = "specialty_draft"
USE_DAYS = 30
OPENED, LOADED = "open_project", "project_skill"


# ---- a draft waiting for its publisher ------------------------------------------------


def _open_tasks(project: AgentProject):
    return AgentTask.objects.filter(services.task_read_q(None), project=project, origin=DRAFT_ORIGIN, status__in=AgentTask.LIVE_STATUSES)


def draft_waits(project: AgentProject, rev: ProjectFilesRevision, by) -> None:
    """Tell the lead agent that draft `rev`, by someone who may not publish it, waits. Never
    raises: the draft is saved whether or not the task could be."""
    if not project.is_specialty or project.agent_id is None:
        return
    what = " ".join(rev.message.split())
    fields = {"title": f"Review draft {rev.number} of the {project.name} specialty"[:300],
              "next_action": "Read the draft on the project page, then publish or discard it",
              "notes": f"{what}\n\n{project.address}, revision {rev.number}".strip(),
              "done_when": f"draft {rev.number} of {project.address} is published or discarded"}
    try:
        with transaction.atomic():
            task = _open_tasks(project).first()
            if task is not None:
                services.patch_task(task, fields, by_user=by)
                return
            services.create_tasks(None, [{**fields, "status": AgentTask.TODO, "origin": DRAFT_ORIGIN,
                                          "project": project.address, "assignee": f"agent:{project.agent.slug}"}],
                                  workspace=project.workspace_id, by_user=by)
    except Exception:  # noqa: BLE001 — the task must not undo the draft
        logger.exception("specialty %s: no task for draft %s", project.address, rev.number)


def draft_settled(project: AgentProject, by, *, published: bool) -> None:
    """The waiting draft was published or discarded: close its task. Never raises."""
    if not project.is_specialty:
        return
    try:
        with transaction.atomic():
            for task in _open_tasks(project):
                services.patch_task(task, {"status": AgentTask.DONE if published else AgentTask.DECLINED}, by_user=by)
    except Exception:  # noqa: BLE001 — the task must not undo the publish
        logger.exception("specialty %s: could not close its draft task", project.address)


# ---- is it used ------------------------------------------------------------------------


def use(project: AgentProject, days: int = USE_DAYS) -> dict:
    """`{days, opened, loaded, skills: {name: n}, agents: [{slug, opened, loaded}]}` over the
    last `days`. `agents` names only those on the specialty; everyone else is in the totals."""
    # By label, not import: the call log is `mcp`'s, a layer above.
    log = django_apps.get_model("mcp", "MCPAuditLog")
    rows = (log.objects.filter(tool__in=(OPENED, LOADED), ok=True,
                               created_at__gte=timezone.now() - timedelta(days=days))
            .filter(Q(args_summary=project.address) | Q(args_summary__startswith=f"{project.address} "))
            .order_by().values_list("tool", "args_summary", "user_id").annotate(n=Count("pk")))
    by_login = {a.user_id: a.slug for a in Agent.objects.filter(
        Q(pk=project.agent_id) | Q(member_projects=project), user_id__isnull=False).only("user_id", "slug")}
    skills: dict[str, int] = {}
    agents = {slug: {"slug": slug, "opened": 0, "loaded": 0} for slug in sorted(by_login.values())}
    total = {"opened": 0, "loaded": 0}
    for tool, summary, user_id, n in rows:
        key = "opened" if tool == OPENED else "loaded"
        total[key] += n
        if key == "loaded":
            name = summary.removeprefix(project.address).strip()
            skills[name] = skills.get(name, 0) + n
        if user_id in by_login:
            agents[by_login[user_id]][key] += n
    return {"days": days, **total, "skills": skills, "agents": list(agents.values())}
