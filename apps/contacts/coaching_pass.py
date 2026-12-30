"""Does an agent that people are coached by really coach? A coach is designated and people opt in
(`session_reviewers`), and neither makes a pass run: that takes a schedule a person set up and live settings in the
agent's own repo. Said to the coach's readiness check (`apps/agents/facts.py`) and on the person's coaching setting.
"""
from __future__ import annotations

from apps.canopy_sessions.models import CoachingOptIn, CoachingRole
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership

#: What a schedule that runs the coaching pass is seeded with.
PASS_PROMPT = "/canopy:coach"
#: The name of the readiness check's row about coaching (canopy, `agent_doctor.check_coaching`).
CHECK_NAME = "Coaching"

NOT_SCHEDULED = f"no schedule runs the coaching pass (one whose prompt is {PASS_PROMPT})"
SWITCHED_OFF = "the schedule that runs the coaching pass is switched off or paused"
OWN_LOGIN = ("the schedule that runs the coaching pass was set up by the agent's own login, so it may read nobody's "
             "sessions: a person must set it up")

SAY_NO_SCHEDULE = "No weekly coaching is scheduled for this agent, so it looks at your sessions only when you ask it to."
SAY_HELD = ("This agent's settings hold every coaching note back, so it sends you nothing. Its owner can switch "
            "coaching on.")


def schedule_problem(agent) -> str:
    """Why `agent`'s coaching pass does not run by itself, or ""."""
    from apps.harness.models import AgentSchedule  # noqa: PLC0415 — harness imports contacts

    mine = [s for s in AgentSchedule.objects.filter(agent=agent, kind=AgentSchedule.CRON)
            if s.prompt.strip().startswith(PASS_PROMPT)]
    if not mine:
        return NOT_SCHEDULED
    on = [s for s in mine if s.enabled and not s.paused_until]
    if not on:
        return SWITCHED_OFF
    if all(s.created_by_id is not None and s.created_by_id == agent.user_id for s in on):
        return OWN_LOGIN
    return ""


def of_agent(agent) -> dict | None:
    """What `agent`'s readiness check needs to know about its coaching; None when it coaches nowhere."""
    roles = set(CoachingRole.objects.filter(agent=agent, revoked_at__isnull=True).values_list("workspace_id", flat=True))
    if not roles:
        return None
    reach = roles | wsvc.descendant_slugs(roles)
    members = WorkspaceMembership.objects.filter(workspace_id__in=reach).values("user_id")
    waiting = CoachingOptIn.objects.filter(revoked_at__isnull=True, user_id__in=members).exists()
    return {"people_waiting": waiting, "schedule_problem": schedule_problem(agent)}


def not_running(agent) -> str:
    """For the person being coached: why this coach sends them nothing by itself, or ""."""
    from apps.harness.models import RunnerDrill  # noqa: PLC0415 — harness imports contacts

    if schedule_problem(agent):
        return SAY_NO_SCHEDULE
    last = (RunnerDrill.objects.filter(agent=agent, finished_at__isnull=False).order_by("-finished_at").first())
    held = last is not None and any(isinstance(c, dict) and c.get("name") == CHECK_NAME and c.get("level") in ("problem", "blocker")
                                    for c in last.checks or [])
    return SAY_HELD if held else ""
