"""Alert source `team_turn_failed`: an agent in a team (`Workspace.TEAM`) failed a turn.

A team's failures stay in the team: the organisation's debugger is not given them and no
investigation is kept (`auto_debug._in_tree`), so without this nobody would hear that a message
was never answered. One `blocking` alert per agent, to the team's owners and admins and nobody
above the team, open while one of its turns failed within `STANDS`. It carries the agent's name and
a link to its turns, never the failure's note: that can quote a conversation, and an alert is
emailed. A turn a person stopped (`auto_debug.stopped_by_a_person`) raises nothing.

A later failure is a new fact (the fingerprint is the newest failed turn), so it reopens a
dismissed alert.
"""
from __future__ import annotations

from datetime import timedelta

from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from .. import auto_debug, turn_access
from ..models import Turn

KIND = "team_turn_failed"
SEVERITY = "blocking"
HANDLER = "people"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)

STANDS = timedelta(days=1)


def _turns_path(workspace: str, slug: str) -> str:
    return f"/w/{workspace}/agents/{slug}/turns"


def reconcile(now) -> list[Raise]:
    newest: dict[int, Turn] = {}
    for turn in (Turn.objects.filter(status=Turn.FAILED, finished_at__gte=now - STANDS,
                                     agent__workspace__kind=Workspace.TEAM)
                 .select_related("agent").order_by("finished_at")):
        if not auto_debug.stopped_by_a_person(turn) and not turn_access.on_personal_project(turn):
            newest[turn.agent_id] = turn
    return [Raise(
        subject_key=f"agent:{turn.agent_id}",
        workspace=turn.agent.workspace_id,
        title=f"{turn.agent.name} could not finish something it was asked",
        body="Whoever asked may not have had an answer. Open it to see what went wrong, then ask again.",
        url=_turns_path(turn.agent.workspace_id, turn.agent.slug),
        scopes=(f"agent:{turn.agent.slug}", f"workspace:{turn.agent.workspace_id}"),
        fingerprint=str(turn.pk),
    ) for turn in newest.values()]


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    role = wsvc.member_role(user, alert.workspace_id)
    if role is None or not perms.role_allows(role, perms.MEMBERS_MANAGE):
        return []
    return [Action("turns", "See what went wrong", closes=False, href=alert.url), DISMISS]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"team_turn_failed has no handler for {action_id!r}")
