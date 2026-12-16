"""What each kind of app offers a person's menu, in ONE shape (`Offer`). The menu never asks what kind of app an offer
came from or where the app runs; it asks only these providers, each of which answers "what may this person put in
their menu from me?" from what the web can see: which apps exist and whether the person may use them.

* `workspace_offers`: every workspace app the person may open (`workspace_apps.access.openable_across`), its pages as
  the items under it, grouped as its own header groups them.
* `store_offers`: what the apps in canopy's store declare (`local_apps.services.menu_offers`, from each app's published
  version, whether or not the person installed it anywhere), with the agents the person may use as items under it
  when the app asks for an agent.

A new kind of app is a new provider here returning `Offer`s, nothing else (`tests/test_account_menu.py` holds every
provider to the shape)."""
from __future__ import annotations

from dataclasses import dataclass, field

from apps.local_apps import services as local_apps
from apps.workspace_apps import access as app_access

#: The add list's heading for what canopy's own store offers.
CANOPY = "Canopy"


@dataclass(frozen=True)
class Child:
    """One item under an entry. `id` is unique within its entry (a page's slug, `agent:<ws>/<slug>`, `link:<path>`)."""
    id: str
    label: str
    path: str


@dataclass(frozen=True)
class Offer:
    #: Stable and unique: "<provider>:<…>:<…>", what the person's menu stores.
    id: str
    label: str
    #: Where the entry itself opens.
    path: str
    #: The app it comes from, and where (a workspace's name, or `CANOPY`): how the add list groups it.
    source: str
    group: str
    #: Every item that may show under it, in order; the person may keep fewer. Empty: the entry is one link.
    children: tuple[Child, ...] = field(default_factory=tuple)
    #: How the app groups its items, `{"primary": [ids], "groups": [{"label", "pages": [ids]}]}` (a workspace app's
    #: manifest `menu`), drawn by the SPA's `buildMenu`; None: one list.
    child_menu: dict | None = None


def workspace_offers(request) -> list[Offer]:
    user = request.user
    out = []
    for inst in app_access.openable_across(request):
        base = f"/w/{inst.workspace_id}/apps/{inst.key}"
        pages = [p for p in app_access.visible_pages(inst.manifest, app_access.roles_for(user, inst), public=False)
                 if p.get("nav", True)]
        many = len(pages) > 1
        out.append(Offer(
            id=f"workspace:{inst.workspace_id}:{inst.key}", label=inst.name, path=base, source=inst.name,
            group=inst.workspace.display_name or inst.workspace_id,
            children=tuple(Child(p["slug"], p.get("title") or p["slug"], f"{base}/{p['slug']}") for p in pages)
            if many else (),
            child_menu=inst.manifest.get("menu") if many else None))
    return out


def store_offers(request) -> list[Offer]:
    user = request.user
    agents: list[dict] | None = None
    out = []
    for app_key, app_name, item in local_apps.menu_offers():
        children = [Child(f"link:{link['path']}", link["label"], link["path"]) for link in item.get("links") or []]
        if item.get("pick") == "agent":
            agents = agents if agents is not None else local_apps.usable_agents(user)
            children += [Child(f"agent:{a['workspace']}/{a['slug']}", a["name"],
                               f"{item['path']}?agent={a['slug']}&workspace={a['workspace']}") for a in agents]
        out.append(Offer(id=f"store:{app_key}:{item['key']}", label=item["label"], path=item["path"], source=app_name,
                         group=CANOPY, children=tuple(children)))
    return out


PROVIDERS = (store_offers, workspace_offers)


def offers(request) -> dict[str, Offer]:
    """Everything the person may have in their menu, by id, in the add list's order."""
    return {o.id: o for provider in PROVIDERS for o in provider(request)}
