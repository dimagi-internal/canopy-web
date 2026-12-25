"""Kind: connect a host site to a workspace, and link it to the product it reports for.

Stands in for `POST /api/workspaces/{slug}/host-sites` followed by `PATCH /api/products/{slug}` with `site`: an agent
that set a site's side up fills everything in, and an owner reads it and signs. The route needs an owner of the
workspace and a passkey from a browser, because a connected site's key can vouch for who its visitors are; this kind
asks for the same, so it carries `step_up`.

The agent reads the values with `discover_site` before it files, which a workspace admin's login may: values the site
signed itself, not ones a person typed. It carries only what connecting needs. What lets a site do more (act-as-you's Sign-in issuer and MCP server, the reply
webhook, Claude calls) is set on the site's card by hand. The keys come from a Signing keys URL, never pasted: a URL
names whose site it is, which the approver can check, and a pasted key does not.
"""
from __future__ import annotations

from urllib.parse import urlparse

from pydantic import Field

from apps.common.schemas import StrictModel
from apps.embedding import embed_apps
from apps.embedding.audit import record as audit
from apps.embedding.site_fields import AGENTS, KEYS_URL, SITE_URLS, described
from apps.products import services as products
from apps.products.models import Product
from apps.tokens.models import EmbedAuditLog
from apps.workspaces import permissions as perms
from apps.workspaces.models import Workspace

from . import Described, ExecError, Kind, KindError, register


class Params(StrictModel):
    workspace: str
    name: str = Field(max_length=100, pattern=r"^[A-Za-z0-9_-]+$",
                      description=described("name", "What the site calls itself when it signs."))
    jwks_url: str = Field(max_length=500, pattern=r"^https://[!-~]+$",
                          description=described("jwks_url", "Where the site publishes its public keys."))
    origins: list[str] = Field(default_factory=list, max_length=10,
                               description=described("origins", "Addresses whose pages may show the agent panel; none "
                                                                "for a site that only reports."))
    agents: list[str] = Field(default_factory=list, max_length=20,
                              description=described("agents", "Agents its panel may offer, by slug."))
    product: str = Field("", max_length=64, description="A product of the workspace to link the site to, by slug.")


def _workspace(slug: str) -> Workspace:
    ws = Workspace.objects.filter(slug=slug).first()
    if ws is None:
        raise KindError(f"there is no workspace {slug!r}")
    return ws


def _host(url: str) -> str:
    """The host a Signing keys URL is really on; a URL that hides it (`https://good.example@evil.example`) is refused."""
    try:
        parsed = urlparse(url)
        host, at = parsed.hostname, parsed.username is not None or parsed.password is not None
    except ValueError:
        host, at = None, False
    if not host or at:
        raise KindError(f"{KEYS_URL} (jwks_url) is a plain https address, with no user name in it")
    return host


def _product(ws: Workspace, slug: str) -> Product | None:
    if not slug:
        return None
    product = Product.objects.select_related("site").filter(slug=slug, workspace=ws).first()
    if product is None:
        raise KindError(f"{ws.slug} has no product {slug!r}")
    return product


@register
class HostSiteConnect(Kind):
    slug = "workspace.host_site.connect"
    label = "Connect a site"
    params_model = Params
    needs = "an owner of the workspace, with a passkey confirmation"
    does = ("Registers the site in the workspace (Settings › Host sites) with the address of its public keys, and links "
            "it to `product` when one is named, so the site may report for it. Before filing, read the site's own values "
            "with `discover_site` and its address, and use those; ask a person only for what the site does not publish.")
    step_up = True

    def describe(self, p: Params) -> Described:
        ws = _workspace(p.workspace)
        host, product = _host(p.jwks_url), _product(ws, p.product)
        plan = [f"The site \"{p.name}\" is connected to {ws.display_name} ({ws.slug})",
                f"{KEYS_URL}: {p.jwks_url}. canopy trusts what is signed with the keys {host} publishes there. "
                f"Whoever controls {host} controls those keys"]
        if product is not None:
            old = product.site if product.site_id and product.site.revoked_at is None and product.site.name != p.name \
                else None
            plan.append(f"It may report for the product {product.name}: how much each area is used, its errors and its "
                        "list of areas" + (f". It replaces the site \"{old.name}\", which stops reporting for it"
                                           if old else ""))
        plan.append(f"{SITE_URLS}: {', '.join(p.origins)}. Pages there may show the agent panel" if p.origins
                    else f"{SITE_URLS}: none. It may not show the agent panel anywhere")
        if p.agents:
            plan.append(f"{AGENTS}: {', '.join(p.agents)}")
        plan.append("A connected site may also tell canopy who its visitors are, members of this workspace included. "
                    "Disconnect it at any time in Settings › Host sites")
        return Described(
            workspace=ws.slug,
            title=f"Connect the site {p.name} to {ws.display_name}",
            summary=f"{p.name}, whose keys are on {host}, would be connected to {ws.display_name}"
                    + (f" and report for {product.name}." if product is not None else "."),
            plan=plan,
            scopes=[f"workspace:{ws.slug}", *([f"product:{product.slug}"] if product is not None else [])])

    def may_approve(self, user, p: Params, d: Described) -> bool:
        return perms.can(user, p.workspace, perms.OWN)

    def lapsed(self, p: Params) -> str | None:
        if products.sites_of(p.workspace).filter(name=p.name).exists():
            return f"{p.workspace} already has a site named {p.name}"
        return None

    def execute(self, user, p: Params, request) -> dict:
        ws = _workspace(p.workspace)
        try:
            app = embed_apps.register(user=user, workspace_slug=ws.slug, name=p.name, origins=p.origins,
                                      agents=p.agents, jwks_url=p.jwks_url)
            product = _product(ws, p.product)
            if product is not None:
                products.edit_product(product, site=app.name)
        except embed_apps.EmbedAppError as exc:
            raise ExecError(exc.message) from exc
        except (products.AreaError, KindError) as exc:
            raise ExecError(str(exc)) from exc
        audit(event=EmbedAuditLog.CONNECT, app=app, actor=user,
              detail=f"approval={request.pk} origins={app.frame_origins()} agents={p.agents}")
        return {"site": app.name, "workspace": ws.slug, "product": p.product}
