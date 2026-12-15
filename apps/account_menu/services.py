"""The menu behind a person's picture: ONE list every kind of app adds to (docs/architecture/account-menu.md).

* A LOCAL app (on their own computer) adds the items its manifest declares (`local_apps.manifest._menu`, e.g. Voice
  assistant), once they turn them on in its settings; an item may list agents to open it for, and links beside them.
* A WORKSPACE app, from any workspace they can open it in, is there because they added it (`AppMenuPin`). It opens the
  app, and its pages are its sub-menu, grouped as the app groups them on its own header (`pages` + `page_menu`,
  grouped by the frontend's one `buildMenu`).

Each entry has a stable `id`; the person's order (`AccountMenuOrder`) arranges them. A new kind of entry is a new
`kind` here, never a second menu."""
from __future__ import annotations

from dataclasses import dataclass, field

from django.db import transaction

from apps.local_apps import services as local_apps
from apps.local_apps.models import LocalAppMenuChoice
from apps.workspace_apps import access as app_access
from apps.workspace_apps.models import AppInstallation, AppMenuPin

from .models import AccountMenuOrder

LOCAL, WORKSPACE = "local", "workspace"
#: A menu item lists a few agents to tap, not a directory.
MAX_AGENTS = 12


class Refused(Exception):  # noqa: N818 — the same name as the other apps' services.Refused
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass
class Entry:
    id: str
    kind: str
    label: str
    path: str
    #: The app that adds it (a local app's name, or the workspace app's own name).
    source: str
    workspace: str = ""
    workspace_name: str = ""
    #: "agent": the entry opens for one of `agents` (`path?agent=&workspace=`).
    pick: str = ""
    agents: list[dict] = field(default_factory=list)
    #: True once the person chose which agents it lists.
    chosen: bool = False
    #: Other pages a local app lists beside its agents (Meeting, under Voice assistant).
    links: list[dict] = field(default_factory=list)
    #: A workspace app's pages the person may open, in its order, and how the app groups them.
    pages: list[dict] = field(default_factory=list)
    page_menu: dict | None = None
    #: What identifies it to the app that added it: a local app's (app, item), a workspace app's key.
    local_app: str = ""
    local_item: str = ""
    app_key: str = ""
    #: Where the app that adds it is set up: a local app's own page (its other settings), or the workspace app.
    settings_path: str = ""


@dataclass
class Available:
    """Something the person may have in their menu, in it or not: every item their local apps offer and every
    workspace app they can open. `group` is where it comes from ("On your computers", or a workspace's name)."""
    id: str
    kind: str
    label: str
    source: str
    group: str
    in_menu: bool


ON_YOUR_COMPUTERS = "On your computers"


def local_id(app: str, item: str) -> str:
    return f"{LOCAL}:{app}:{item}"


def workspace_id(workspace: str, key: str) -> str:
    return f"{WORKSPACE}:{workspace}:{key}"


# ---- what each kind of app adds ------------------------------------------------------------------------------------

def _layout(user) -> AccountMenuOrder:
    return AccountMenuOrder.objects.filter(user=user).first() or AccountMenuOrder(user=user)


def _local_settings_path(inst) -> str:
    return f"/w/{inst.workspace_id}/apps/personal/{inst.template.key}" if inst.workspace_id else ""


def _local_entries(user, hidden: set[str]) -> list[Entry]:
    """Each local-app item that is on, with the agents it lists. A chosen list checks only those agents, which keeps
    the menu quick for someone who can use many; an unchosen one lists all."""
    choices = {(c.app, c.item): c.agents for c in LocalAppMenuChoice.objects.filter(user=user)}
    everyone: list[dict] | None = None
    out = []
    for inst, item in local_apps.menu_items(user):
        app, key = inst.template.key, item["key"]
        if local_id(app, key) in hidden:
            continue
        agents: list[dict] = []
        if item["pick"] == "agent":
            if (app, key) in choices:
                wanted = [(a["workspace"], a["slug"]) for a in choices[(app, key)]]
                usable = {(a["workspace"], a["slug"]): a for a in local_apps.usable_agents(user, only=set(wanted))}
                agents = [usable[w] for w in wanted if w in usable]
            else:
                everyone = everyone if everyone is not None else local_apps.usable_agents(user)
                agents = everyone
        out.append(Entry(id=local_id(app, key), kind=LOCAL, label=item["label"], path=item["path"],
                         source=inst.template.name, pick=item["pick"], agents=agents, chosen=(app, key) in choices,
                         links=item.get("links") or [], local_app=app, local_item=key,
                         settings_path=_local_settings_path(inst)))
    return out


def _workspace_entry(user, inst: AppInstallation) -> Entry:
    base = f"/w/{inst.workspace_id}/apps/{inst.key}"
    pages = [{"slug": p["slug"], "title": p.get("title") or p["slug"], "path": f"{base}/{p['slug']}"}
             for p in app_access.visible_pages(inst.manifest, app_access.roles_for(user, inst), public=False)
             if p.get("nav", True)]
    return Entry(id=workspace_id(inst.workspace_id, inst.key), kind=WORKSPACE, label=inst.name, path=base,
                 source=inst.name, workspace=inst.workspace_id,
                 workspace_name=inst.workspace.display_name or inst.workspace_id,
                 pages=pages if len(pages) > 1 else [], page_menu=inst.manifest.get("menu") if len(pages) > 1 else None,
                 app_key=inst.key, settings_path=base)


def _added_apps(request) -> list[AppInstallation]:
    """The workspace apps the person added that they can still open, in the order they added them. A pin they can no
    longer open stays stored (it comes back with their access) and is not listed."""
    pinned = list(AppMenuPin.objects.filter(user=request.user).values_list("installation_id", flat=True))
    if not pinned:
        return []
    open_ = {i.pk: i for i in app_access.openable_across(request, AppInstallation.objects.filter(pk__in=pinned))}
    return [open_[pk] for pk in pinned if pk in open_]


def entries(request) -> list[Entry]:
    """The whole menu, in the person's order."""
    user = request.user
    layout = _layout(user)
    items = _local_entries(user, set(layout.hidden)) + [_workspace_entry(user, i) for i in _added_apps(request)]
    rank = {eid: n for n, eid in enumerate(layout.ids)}
    return sorted(items, key=lambda e: (0, rank[e.id]) if e.id in rank else (1, 0))  # stable: defaults keep place


# ---- what the person changes -------------------------------------------------------------------------------------

def available(request) -> list[Available]:
    """Everything the person may have in their menu: their local apps' items, then every workspace app they can open
    in every workspace they are in, each saying whether it is in the menu now."""
    user = request.user
    hidden = set(_layout(user).hidden)
    pinned = set(AppMenuPin.objects.filter(user=user).values_list("installation_id", flat=True))
    out = [Available(id=local_id(inst.template.key, item["key"]), kind=LOCAL, label=item["label"],
                     source=inst.template.name, group=ON_YOUR_COMPUTERS,
                     in_menu=on and local_id(inst.template.key, item["key"]) not in hidden)
           for inst, item, on in local_apps.menu_offers(user)]
    out += [Available(id=workspace_id(i.workspace_id, i.key), kind=WORKSPACE, label=i.name, source=i.name,
                      group=i.workspace.display_name or i.workspace_id, in_menu=i.pk in pinned)
            for i in app_access.openable_across(request)]
    return out


def _parse(entry_id: str) -> tuple[str, str, str]:
    kind, _, rest = entry_id.partition(":")
    first, _, second = rest.partition(":")
    if kind not in (LOCAL, WORKSPACE) or not first or not second:
        raise Refused(404, "no such entry")
    return kind, first, second


def _openable(user, workspace: str, key: str) -> AppInstallation:
    inst = AppInstallation.objects.filter(workspace_id=workspace, key=key).select_related("workspace").first()
    if inst is None or not app_access.may_open(user, inst):
        raise Refused(404, f"no app '{key}' you can open in '{workspace}'")
    return inst


def set_in_menu(user, entry_id: str, on: bool) -> None:
    """Put an entry in the menu or take it out, whichever app it comes from. A workspace app is pinned (only one the
    person can open: anything else is the same 404, never a write there); a local app's item is switched on or off in
    that app, or, when the app has no switch for it, kept out by the menu itself."""
    kind, first, second = _parse(entry_id)
    if kind == WORKSPACE:
        inst = _openable(user, first, second)
        if on:
            AppMenuPin.objects.get_or_create(user=user, installation=inst)
        else:
            AppMenuPin.objects.filter(user=user, installation=inst).delete()
        return
    try:
        switched = local_apps.set_menu_item(user, first, second, on)
    except local_apps.Refused as exc:
        raise Refused(exc.status, str(exc)) from exc
    with transaction.atomic():
        layout = _layout(user)
        hidden = [h for h in layout.hidden if h != entry_id]
        if not on and not switched:
            hidden.append(entry_id)
        layout.hidden = hidden
        layout.save()


def choose_agents(user, app: str, item: str, wanted: list[tuple[str, str]]) -> None:
    """Which agents a local app's agent item lists, in order; none goes back to every agent they may use."""
    entry = next((i for inst, i in local_apps.menu_items(user) if (inst.template.key, i["key"]) == (app, item)), None)
    if entry is None:
        raise Refused(404, "that item isn't in your menu")
    if entry["pick"] != "agent":
        raise Refused(422, "that item doesn't list agents")
    wanted = list(dict.fromkeys(wanted))
    if len(wanted) > MAX_AGENTS:
        raise Refused(422, f"choose at most {MAX_AGENTS} agents")
    if not wanted:
        LocalAppMenuChoice.objects.filter(user=user, app=app, item=item).delete()
        return
    usable = {(a["workspace"], a["slug"]) for a in local_apps.usable_agents(user, only=set(wanted))}
    if missing := [f"{ws}/{slug}" for ws, slug in wanted if (ws, slug) not in usable]:
        raise Refused(403, f"you can't use: {', '.join(missing)}")
    LocalAppMenuChoice.objects.update_or_create(
        user=user, app=app, item=item, defaults={"agents": [{"workspace": ws, "slug": slug} for ws, slug in wanted]})


def reorder(request, ids: list[str]) -> None:
    """Keep the menu in this order. Only ids of entries in it now count; the rest follow in their default places."""
    present = {e.id for e in entries(request)}
    with transaction.atomic():
        layout = _layout(request.user)
        layout.ids = [i for i in dict.fromkeys(ids) if i in present]
        layout.save()
