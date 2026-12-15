from __future__ import annotations

from typing import Any, Literal

from ninja import Schema
from pydantic import ConfigDict


class MenuAgentOut(Schema):
    slug: str
    name: str
    workspace: str


class MenuLinkOut(Schema):
    label: str
    path: str


class MenuPageOut(Schema):
    slug: str
    title: str
    path: str


class AccountMenuEntryOut(Schema):
    #: Stable: "local:<app>:<item>" or "workspace:<workspace>:<key>". What `PUT /order` takes.
    id: str
    #: "local": a local app on your computer adds it (you turned it on in its settings). "workspace": you added
    #: a workspace app, from any workspace you are in.
    kind: Literal["local", "workspace"]
    label: str
    #: A canopy-web path. With `pick` = "agent" the entry lists `agents`, each opening
    #: `path?agent=<slug>&workspace=<slug>`.
    path: str
    #: The app that adds it.
    source: str
    #: A workspace app's workspace, named in the menu when entries span more than one.
    workspace: str = ""
    workspace_name: str = ""
    pick: str = ""
    #: The agents it lists: the ones you chose, or every one you may use.
    agents: list[MenuAgentOut] = []
    #: True once you chose which agents it lists.
    chosen: bool = False
    #: Other pages a local app lists beside its agents (Meeting, under Voice assistant).
    links: list[MenuLinkOut] = []
    #: A workspace app's pages you may open (only when more than one): its sub-menu, grouped by `page_menu`, the
    #: grouping the app declares for its own header ({"primary": [slugs], "groups": [{"label", "pages"}]}).
    pages: list[MenuPageOut] = []
    page_menu: dict[str, Any] | None = None
    #: A local app's (app, item), for choosing its agents; a workspace app's key.
    local_app: str = ""
    local_item: str = ""
    app_key: str = ""
    #: Where the app that adds it is set up: a local app's own page, or the workspace app.
    settings_path: str = ""


class AccountMenuOut(Schema):
    items: list[AccountMenuEntryOut]


class MenuAgentsOut(Schema):
    #: Every agent you may use, to choose from.
    agents: list[MenuAgentOut]


class MenuAgentRef(Schema):
    workspace: str
    slug: str


class MenuAgentsIn(Schema):
    #: The agents to list, in order. Empty goes back to every agent you may use.
    agents: list[MenuAgentRef]


class MenuOrderIn(Schema):
    model_config = ConfigDict(extra="forbid")

    #: Entry ids, first to last. Entries left out follow in their default places.
    ids: list[str]


class MenuAvailableOut(Schema):
    """Something you can have in your menu, and whether it is there now."""
    id: str
    kind: Literal["local", "workspace"]
    label: str
    #: The app it comes from.
    source: str
    #: Where it comes from: "On your computers" for a local app's item, else the workspace's name.
    group: str
    in_menu: bool
