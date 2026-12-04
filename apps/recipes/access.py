"""Who may read and change a recipe and its runs — the ONE place that decides.

A recipe's access is the list its `access_scope` names, always ANDed with the
tenant scope (a member of the recipe's workspace, guests excluded as everywhere):

* `workspace` — the workspace's members read it; `content.write` there changes it.
* `project`   — the project's readers (`agents.services.project_read_q`, so a
  personal project's lead and its agents' logins only) read it; changing it also
  needs to be ON the project (its lead or a member, `project_members.is_member`)
  or the login of an agent on it.
* `agent`     — whoever the agent's access list lets in (THE rule,
  `turn_context.for_asker`, not refused) reads it; changing it also needs `write`
  or `agent_edit` on the agent (`access.may_edit_agent`), or being its admin.

Every change needs `content.write` in the recipe's workspace first. Deleting a
recipe or a run is its creator's, or a workspace admin's (`retention.manage`:
how long content is kept). A run inherits its recipe's access; the agent that
runs it may also write it under its own login. Unreadable is a 404, never a 403.

Lists filter with one `Q` (`readable_q`): an agent-scoped recipe's agents are
judged once each from facts read in bulk (`standings.Standings`), never per row.
"""
from __future__ import annotations

from django.db.models import Q
from ninja.errors import HttpError

from apps.agents import access as agent_access
from apps.agents import project_members, roles, turn_context
from apps.agents.models import Agent
from apps.agents.services import may_read_project, project_read_q
from apps.agents.standings import Standings
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from .models import Recipe, RecipeRun


def _user(request):
    user = getattr(request, "user", None)
    return user if getattr(user, "is_authenticated", False) else None


def _readable_agent_ids(user, agents) -> set[int]:
    """The agents among `agents` whose access list lets `user` in, read once."""
    agents = list(agents)
    if user is None or not agents:
        return set()
    st = Standings([user], agents)
    return {a.pk for a in agents
            if not turn_context.for_asker(a, user, verified=True, channel="canopy_web",
                                          standing=st.of(user, a), lines=st.lines_of(a)).refused}


def _q(user, slugs: set[str], prefix: str = "") -> Q:
    """Recipes `user` may read among those in `slugs`, as a filter (`prefix` reaches a
    recipe from another model, e.g. "recipe_run__recipe__")."""
    p = prefix
    if user is None or not slugs:
        return Q(**{f"{p}pk__in": []})
    tenant = Q(**{f"{p}workspace_id__in": slugs})
    agents = Agent.objects.filter(recipes__access_scope=Recipe.AGENT,
                                  recipes__workspace_id__in=slugs).distinct()
    scoped = (Q(**{f"{p}access_scope": Recipe.WORKSPACE})
              | (Q(**{f"{p}access_scope": Recipe.PROJECT}) & project_read_q(user, f"{p}project__"))
              | Q(**{f"{p}access_scope": Recipe.AGENT,
                     f"{p}agent_id__in": _readable_agent_ids(user, agents)}))
    return tenant & scoped


def readable_q(request, prefix: str = "") -> Q:
    """For a LIST: the read rule's tenant scope (`wsvc.request_workspace_slugs`, a
    caller in several organisations names one) and each recipe's own list."""
    return _q(_user(request), wsvc.request_workspace_slugs(request), prefix)


def by_id_q(request, prefix: str = "") -> Q:
    """For a read BY ID or slug: every membership (`wsvc.request_member_slugs`), never refused."""
    return _q(_user(request), wsvc.request_member_slugs(request), prefix)


def may_read(request, recipe: Recipe) -> bool:
    return Recipe.objects.filter(pk=recipe.pk).filter(by_id_q(request)).exists()


def may_write(user, recipe: Recipe) -> bool:
    """May `user` change the recipe: add a version, start, copy, update or share a run."""
    if user is None or not perms.can(user, recipe.workspace_id, perms.CONTENT_WRITE):
        return False
    if recipe.access_scope == Recipe.WORKSPACE:
        return True
    if recipe.access_scope == Recipe.PROJECT:
        project = recipe.project
        if not may_read_project(user, project):
            return False
        on_it = [a for a in [project.agent, *project.member_agents.all()] if a is not None]
        return project_members.is_member(project, user) or any(a.is_own_login(user) for a in on_it)
    agent = recipe.agent
    if agent.is_admin(user) or agent_access.may_edit_agent(user, agent):
        return True
    d = turn_context.for_asker(agent, user, verified=True, channel="canopy_web")
    return not d.refused and roles.WRITE in d.held_permissions


def may_delete(user, recipe: Recipe, run: RecipeRun | None = None) -> bool:
    """Its creator (the recipe's, or the run's) while they may change the recipe, or a
    workspace admin."""
    if user is None:
        return False
    if perms.can(user, recipe.workspace_id, perms.RETENTION_MANAGE):
        return True
    creators = {recipe.created_by_id} | ({run.created_by_id} if run is not None else set())
    return user.pk in creators and may_write(user, recipe)


def may_write_run(user, run: RecipeRun) -> bool:
    """A run is changed by whoever may change its recipe, or by the agent running it."""
    return may_write(user, run.recipe) or run.agent_run.agent.is_own_login(user)


# ---- resolving, 404 for what the caller may not read ------------------------


def recipe_or_404(request, slug: str) -> Recipe:
    """The recipe named `slug` the caller may read. Slugs are per workspace: the pinned
    workspace's wins; otherwise a slug two readable workspaces share is a 422."""
    found = list(Recipe.objects.select_related("project", "agent", "workspace")
                 .filter(slug=slug).filter(by_id_q(request)))
    pinned = getattr(request, "workspace_slug", None)
    if pinned:
        exact = [r for r in found if r.workspace_id == pinned]
        found = exact or found
    if not found:
        raise HttpError(404, f"recipe '{slug}' not found")
    if len(found) > 1:
        raise HttpError(422, f"recipe '{slug}' is in {len(found)} of your workspaces "
                             f"({', '.join(sorted(r.workspace_id for r in found))}); "
                             "name one: /api/w/<workspace>/recipes/…")
    return found[0]


def run_or_404(request, ext_id: str) -> RecipeRun:
    run = (RecipeRun.objects.select_related("recipe", "recipe__project", "recipe__agent", "version",
                                            "agent_run", "agent_run__agent")
           .filter(agent_run__ext_id=ext_id).filter(by_id_q(request, "recipe__")).first())
    if run is None:
        raise HttpError(404, f"recipe run '{ext_id}' not found")
    return run


def require_write(request, recipe: Recipe) -> None:
    if not may_write(_user(request), recipe):
        raise HttpError(403, _write_refusal(recipe))


def require_write_run(request, run: RecipeRun) -> None:
    if not may_write_run(_user(request), run):
        raise HttpError(403, _write_refusal(run.recipe))


def require_delete(request, recipe: Recipe, run: RecipeRun | None = None) -> None:
    if not may_delete(_user(request), recipe, run):
        raise HttpError(403, "deleting this needs to be its creator (and able to change the recipe) "
                             "or a workspace admin")


def _write_refusal(recipe: Recipe) -> str:
    if recipe.access_scope == Recipe.PROJECT:
        return (f"changing this recipe needs the editor role in {recipe.workspace_id} and being on "
                f"project {recipe.project.handle}")
    if recipe.access_scope == Recipe.AGENT:
        return (f"changing this recipe needs the editor role in {recipe.workspace_id} and write on "
                f"agent {recipe.agent.slug}")
    return f"changing this recipe needs the editor role in {recipe.workspace_id}"


# ---- the agent-run registry (`agent_runs.kinds`) -----------------------------


def agent_run_read_q(request) -> Q:
    """Recipe runs' `AgentRun` rows the caller may read, for the generic run routes."""
    from .models import RUN_KIND  # noqa: PLC0415 — beside its one use

    return Q(kind=RUN_KIND) & by_id_q(request, "recipe_run__recipe__")


def agent_run_may_write(request, agent_run) -> bool:
    run = RecipeRun.objects.select_related("recipe", "agent_run__agent").filter(agent_run=agent_run).first()
    return run is not None and may_write_run(_user(request), run)
