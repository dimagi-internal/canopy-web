"""Questions from learning that only you can answer, on Home.

The attention source for findings: one that `needs` an ANSWER asks its question of ONE person, whoever looks after what
it is about (`asked`), and only while they may decide it (`findings.acts_for`). At most `SHOWN` an organisation at a time,
the most important first; the others follow as these are answered, and all of them are on the Learning page. A question in
canopy's own terms (`attention.plain`) waits there too: a new one is refused when it is written (`emit`)."""
from __future__ import annotations

from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.attention import plain
from apps.attention.types import ASKING, AttentionRow
from apps.workspaces.links import scoped_path

from . import findings, happened, judgment, needs, outputs, places, registry, review
from .api_admin import manager_leg_open
from .models import BrainOutput, LearningGroup

SHOWN = 3


def asked(out: BrainOutput, memo: dict) -> int | None:
    """The user id of the one person `out`'s question is for: the lead of the project it is to be fixed in (`places`),
    its agent's owner, its project's lead, who made its learning group, or the person it is about; for canopy as a whole, or when there is none, who set the learning up."""
    who = None
    if (home := places.homes([out]).get(out.pk)) is not None and home.owner_user_id is not None:
        return home.owner_user_id                     # whoever fixes it decides it, not whoever it happened to
    if out.subject_agent_id is not None:
        who = Agent.objects.filter(pk=out.subject_agent_id).values_list("owner_id", flat=True).first()
    elif out.subject_project_id is not None:
        who = AgentProject.objects.filter(pk=out.subject_project_id).values_list("owner_user_id", flat=True).first()
    elif out.subject_group_id is not None:
        who = LearningGroup.objects.filter(pk=out.subject_group_id).values_list("created_by_id", flat=True).first()
    elif out.subject_user_id is not None:
        return out.subject_user_id
    if who is not None:
        return who
    target, _ = findings._placed(out, memo)
    if target is not None and target.schedule.created_by_id is not None:
        return target.schedule.created_by_id
    return getattr(registry.accountable(out.capability), "pk", None)


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    if not manager_leg_open(request):   # the person themselves only, as the Learning page's review
        return []
    memo: dict = {}
    mine = [o for o in (outputs.visible_to(user, as_person=True)
                        .filter(workspace_id__in=slugs, status=findings.OPEN, judgment__route=judgment.OWNER)
                        .select_related("capability__registered_by", "run"))
            if needs.question(o) and not plain.jargon(needs.question(o))
            and needs.of(o, faded=findings.faded(o, findings.fade_days_of(o, memo)), sure=None) == needs.ANSWER
            and asked(o, memo) == user.pk and findings.acts_for(user, o, memo)]
    if not mine:
        return []
    reach, at, now = findings.breadth(mine), happened.times(mine), timezone.now()
    first = sorted(mine, key=lambda o: (-review.score(o, reach[o.pk], at.get(o.pk), now), o.pk))[:SHOWN]
    about = needs.about(first)
    return [AttentionRow(
        key=f"learning_question:{o.pk}",
        kind="learning_question",
        state=ASKING,
        reason="Yes or no",
        title=needs.question(o),
        body=o.title,
        workspace=o.workspace_id,
        url=scoped_path(o.workspace_id, f"/brain?tab=findings&finding={o.pk}"),
        # Not when it was last seen: seeing it again asks nothing new, so a hidden one stays hidden.
        last_activity_at=o.created_at,
        project=about[o.pk],
        actions=("open",),
        target={"finding": str(o.pk)},
    ) for o in first]
