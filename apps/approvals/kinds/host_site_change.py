"""Kind: add Site URLs and agents to a connected host site, and set its Default agent.

Stands in for `PATCH /api/workspaces/{slug}/host-sites/{id}` with those fields, which only an owner of the workspace
may send: an agent that built a site's side fills the change in, and an owner says yes. The route asks for no passkey
for them, so neither does this.

It only adds, and sets a Default agent only where there is none. A list to replace would undo whatever changed between
filing and the yes; an addition does what the approver read whenever they read it. What decides whom canopy believes or
where it sends things (the signing keys, the Sign-in issuer, the MCP server, the reply webhook) and canopy's own trust
in a site are not in it: by hand only.
"""
from __future__ import annotations

from typing import Annotated

from pydantic import Field

from apps.agents.models import Agent
from apps.common.schemas import StrictModel
from apps.embedding import embed_apps
from apps.embedding.audit import record as audit
from apps.embedding.site_fields import AGENTS, LABELS, SITE_URLS, described
from apps.products import services as products
from apps.tokens.models import AppCredential, EmbedAuditLog
from apps.workspaces import permissions as perms
from apps.workspaces.models import Workspace

from . import Described, ExecError, Kind, KindError, register

DEFAULT_AGENT = LABELS["default_agent"]


class Params(StrictModel):
    workspace: str
    name: str = Field(max_length=100, pattern=r"^[A-Za-z0-9_-]+$",
                      description=described("name", "The host site to change."))
    # Bounded so the whole plan fits in a Slack message: nothing an owner says yes to is cut from it.
    add_origins: list[Annotated[str, Field(max_length=261)]] = Field(
        default_factory=list, max_length=5,
        description=described("origins", "Addresses to add, whose pages may then show the agent panel."))
    add_agents: list[Annotated[str, Field(max_length=80, pattern=r"^[A-Za-z0-9_-]+$")]] = Field(
        default_factory=list, max_length=10, description=described("agents", "Agents to add, by slug."))
    default_agent: str = Field("", max_length=80, pattern=r"^[A-Za-z0-9_-]*$", description=described(
        "default_agent", "The agent its panel opens on, by slug, for a site that has none yet: one it offers "
                         "already or in `add_agents`."))


def _site(p: Params) -> AppCredential | None:
    return products.sites_of(p.workspace).filter(name=p.name).first()


def _urls(p: Params) -> list[str]:
    try:
        return embed_apps._clean_origins(p.add_origins)
    except embed_apps.EmbedAppError as exc:
        raise KindError(exc.message) from exc


@register
class HostSiteChange(Kind):
    slug = "workspace.host_site.change"
    label = "Change a host site"
    params_model = Params
    needs = "an owner of the workspace"
    does = (f"Adds {SITE_URLS} and agents to a site the workspace has already connected (Settings › Host sites), "
            f"and sets its {DEFAULT_AGENT} when it has none. It removes and replaces nothing, and changes neither "
            "the site's keys nor where canopy sends things. An admin of the workspace files it.")
    #: Its refusals tell what a site is set to, which the Host sites page shows an admin and not an editor.
    files_with = perms.INTEGRATIONS

    def describe(self, p: Params) -> Described:
        # Also asked once the request is closed, so what makes it pointless or impossible is `cannot_work`'s to say.
        ws = Workspace.objects.filter(slug=p.workspace).first()
        if ws is None:
            raise KindError(f"there is no workspace {p.workspace!r}")
        plan = []
        if p.default_agent:
            plan.append(f"{DEFAULT_AGENT}: {p.default_agent}. The agent panel opens on it")
        if p.add_agents:
            plan.append(f"{AGENTS}: {', '.join(dict.fromkeys(p.add_agents))} added. The site's visitors may talk to "
                        "them, as far as each agent's own access allows")
        if urls := _urls(p):
            plan.append(f"{SITE_URLS}: {', '.join(urls)} added. Pages there may show the agent panel and call canopy "
                        "from the browser")
        plan.append("Nothing is removed, and the site's keys stay as they are. Undo it in Settings › Host sites")
        return Described(
            workspace=ws.slug,
            title=f"Change the site {p.name} in {ws.display_name}",
            summary=f"{p.name}, already connected to {ws.display_name}, would have its {SITE_URLS} or agents changed.",
            plan=plan, scopes=[f"workspace:{ws.slug}"])

    def may_approve(self, user, p: Params, d: Described) -> bool:
        return perms.can(user, p.workspace, perms.OWN)

    def cannot_work(self, p: Params) -> str:
        app = _site(p)
        if app is None:
            return f"{p.workspace} has no host site named {p.name}"
        there = set(Agent.objects.filter(workspace_id=p.workspace, slug__in=p.add_agents)
                    .values_list("slug", flat=True))
        if missing := [a for a in p.add_agents if a not in there]:
            return f"not agents in {p.workspace}: {', '.join(missing)}"
        offered = set(app.allowed_agents.values_list("agent__slug", flat=True))
        urls = _urls(p)
        if had := [*(u for u in urls if u in app.frame_origins()), *(a for a in p.add_agents if a in offered)]:
            return f"{p.name} already has {', '.join(had)}: leave out what it has"
        if p.default_agent and (now := embed_apps.default_agent_slug(app)):
            return f"{p.name} already opens on {now}: an owner changes that in Settings › Host sites"
        if p.default_agent and p.default_agent not in offered and p.default_agent not in p.add_agents:
            return f"{p.default_agent} is not one of the site's agents: name it in add_agents too"
        if not (urls or p.add_agents or p.default_agent):
            return "it asks for no change"
        return ""

    def lapsed(self, p: Params) -> str | None:
        return None if _site(p) is not None else f"{p.workspace} no longer has a site named {p.name}"

    def execute(self, user, p: Params, request) -> dict:
        # A site connected since under the same name is another site, with other keys: this yes was not for it.
        app = (products.sites_of(p.workspace).filter(name=p.name, created_at__lte=request.created_at)
               .select_for_update().first())
        if app is None:
            raise ExecError(f"the site {p.name} this was asked for is no longer connected to {p.workspace}")
        try:
            embed_apps.add(user=user, app=app, workspace_slug=p.workspace, origins=p.add_origins, agents=p.add_agents,
                           default_agent=p.default_agent)
        except embed_apps.EmbedAppError as exc:
            raise ExecError(exc.message) from exc
        audit(event=EmbedAuditLog.UPDATE, app=app, actor=user,
              detail=f"approval={request.pk} default_agent={p.default_agent!r} added agents={p.add_agents} "
                     f"origins={p.add_origins}")
        return {"site": app.name, "workspace": p.workspace}
