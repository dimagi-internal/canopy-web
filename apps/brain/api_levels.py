"""`GET /api/w/<ws>/brain/levels`: how Brain is doing at each level (system, workspace, project, agent, app, person,
team), for the people who manage learning there. `apps/brain/levels.py` counts it.

PINNED and for learning's managers only (`perms.BRAIN_MANAGE` at the pin, by the management rule `actor.of`: the
person as themselves, or an admin agent's own login in its own turn whose person manages there too; never a learning
run's own turn, an OAuth, delegated, act-as or caller token). Who may see what is decided before anything is counted:
the workspaces are the pin and the ones below it the caller manages, and outputs are only those the caller may read
(`outputs.visible_to`, so system findings only through its system leg). Read only; an MCP tool like the page's other
reads."""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router

from apps.api.auth import session_auth
from apps.api.errors import TYPE_FORBIDDEN, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.workspaces import services as wsvc

from . import actor as actor_mod
from . import levels, person
from .schemas import BrainLevelsOut

router = Router(auth=session_auth, tags=["brain"])


@router.get("/brain/levels", response={200: BrainLevelsOut, **refusals(403, 422)},
            summary="How Brain is doing at each level, here and below (its owners and admins)")
@gate("brain.manage")  # an owner or admin here or above, or a canopy admin; a person or an admin agent
def brain_levels(request: HttpRequest, days: int = levels.WINDOW_DAYS) -> dict:
    """For each level (system, workspace, project, agent, app/repo, person, team): whether anything is learning there
    and, if not, why in words; coverage (sessions read in the window, people whose words were in them, how many agreed;
    a count of people below 3 is null); output; the loop (decided, done, open, open past 21 days, median days to decide
    and to fix); and quality where it exists (predictions held, audit precision). Counts only, over the outputs you may
    read, for this workspace and the ones below it you manage. `days` is the window (1 to 365)."""
    actor = actor_mod.of(request)
    pin = getattr(request, "workspace_slug", None) or ""
    if not pin:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail="name the workspace: call it under /api/w/<workspace>/")
    if not actor.may_manage(pin):
        raise ProblemError(403, f"Only {pin}'s owners and admins (or an ancestor's) see how Brain is doing there",
                           type_=TYPE_FORBIDDEN)
    scope = actor.managed({pin} | wsvc.descendant_slugs({pin}))
    acting = actor if actor.is_agent else None
    return levels.levels(actor.user, scope, pin, as_person=acting is None and person.is_person(request),
                         acting=acting, days=days)
