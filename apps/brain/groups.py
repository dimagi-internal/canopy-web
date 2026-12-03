"""A learning group (`LearningGroup`): several things in canopy learned from together, to find what spans them.

It is a name, what to look for across its members, and the members: workspace projects of its own workspace today (a
member row per thing, so another kind of thing is another column there). It has no board, people, lead, files or page of
its own and never stands in for a project: each project in it keeps its own learning, and a group only ever adds a run
that reads them together (`targets.py`, a target with a `group`).

**Who reads it and what it found**: whoever reads EVERY project it has ever held (`readable`), so what a run says of one
project never reaches someone who does not read that project; a project taken out still counts (`left_at`), and one
deleted leaves a row nobody reads past. **Who changes it, aims a learner at it and runs it**: whoever manages learning on
its workspace, and the lead and admins of any project in it (or that project's member agent working for one of them),
who also read all of it (`api_manage.manages_group`). A project is put in only by someone who manages learning on it.
**What a run reads**: the sessions `core`-tied to the projects in it now that are active workspace projects of its
workspace (`projects_of`); with fewer than two it reads nothing."""
from __future__ import annotations

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.agents.models import AgentProject
from apps.agents.services.projects import project_read_q

from .models import BrainOutput, LearningGroup, LearningGroupMember

#: A group of one is a project: aim the learner at it.
LEAST = 2
MOST = 20


class GroupRefusedError(ValueError):
    """The group asked for may not be made or changed so (a 422 at the route), with the reason in words."""


def readable(user):
    """The groups `user` reads: those all of whose projects, past ones too, they read."""
    unread = (LearningGroupMember.objects.filter(group=OuterRef("pk"))
              .exclude(project__in=AgentProject.objects.filter(project_read_q(user)).values("pk")))
    return LearningGroup.objects.filter(Exists(LearningGroupMember.objects.filter(group=OuterRef("pk")))).exclude(
        Exists(unread))


def current(group: LearningGroup) -> list[AgentProject]:
    """The projects in it now, by handle, whatever state each is in."""
    return list(AgentProject.objects.filter(learning_groups__group=group, learning_groups__left_at__isnull=True)
                .select_related("agent").order_by("handle"))


def projects_of(group: LearningGroup) -> list[AgentProject]:
    """The projects a run for the group reads now: none unless `LEAST` of them can be read together."""
    found = [p for p in current(group) if p.workspace_id == group.workspace_id and p.status == AgentProject.ACTIVE
             and p.visibility == AgentProject.WORKSPACE]
    return found if len(found) >= LEAST else []


def _check(projects) -> None:
    if not LEAST <= len(projects) <= MOST:
        raise GroupRefusedError(f"a learning group holds {LEAST} to {MOST} projects")


@transaction.atomic
def create(*, workspace, handle: str, name: str, about: str, projects, by) -> LearningGroup:
    """Make a group. The caller has checked `by` may aim a learner at each of `projects`."""
    _check(projects)
    if LearningGroup.objects.filter(workspace=workspace, handle=handle).exists():
        raise GroupRefusedError(f"{workspace.slug} already has a learning group {handle}")
    group = LearningGroup.objects.create(workspace=workspace, handle=handle, name=name, about=about, created_by=by)
    LearningGroupMember.objects.bulk_create([LearningGroupMember(group=group, project=p, added_by=by) for p in projects])
    return group


@transaction.atomic
def set_projects(group: LearningGroup, projects, *, by) -> None:
    """Make `projects` the ones in it: one left out stays as a past member, one put back is a member again."""
    _check(projects)
    ids = {p.pk for p in projects}
    group.members.filter(left_at__isnull=True).exclude(project__in=ids).update(left_at=timezone.now())
    for p in projects:
        LearningGroupMember.objects.update_or_create(group=group, project=p, defaults={"left_at": None},
                                                     create_defaults={"added_by": by})


@transaction.atomic
def delete(group: LearningGroup) -> None:
    """Remove it with its targets and their schedules. What it found goes too: nobody could be shown it any more."""
    from . import targets  # noqa: PLC0415 — cycle: targets -> runs -> reading -> groups

    for t in group.targets.all():
        targets.remove(t)
    BrainOutput.objects.filter(subject_type="group", subject=str(group.pk), state=BrainOutput.ACTIVE).update(
        state=BrainOutput.WITHDRAWN, title="", body={}, updated_at=timezone.now())
    group.delete()
