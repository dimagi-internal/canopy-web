from __future__ import annotations

from typing import Any

from ninja import Schema
from pydantic import ConfigDict


class MenuChildOut(Schema):
    #: Unique within its entry.
    id: str
    label: str
    path: str


class AccountMenuEntryOut(Schema):
    #: Stable: "<provider>:<…>:<…>". What every other route takes.
    id: str
    label: str
    #: Where the entry opens (when nothing is kept under it, the entry is just this link).
    path: str
    #: The app it comes from, and where (a workspace's name, or "Canopy").
    source: str
    group: str
    #: The items under it the person keeps, in order.
    children: list[MenuChildOut]
    #: How the app groups those items: {"primary": [ids], "groups": [{"label", "pages": [ids]}]}, or null.
    child_menu: dict[str, Any] | None = None
    #: True when it offers more than one item, so the person may choose which show.
    choosable: bool
    #: True once they narrowed it.
    chosen: bool


class AccountMenuOut(Schema):
    items: list[AccountMenuEntryOut]


class MenuAvailableOut(Schema):
    """Something you can have in your menu, and whether it is there now."""
    id: str
    label: str
    source: str
    group: str
    in_menu: bool


class MenuEntryChildOut(MenuChildOut):
    shown: bool


class MenuEntryChildrenOut(Schema):
    id: str
    label: str
    children: list[MenuEntryChildOut]


class MenuOrderIn(Schema):
    model_config = ConfigDict(extra="forbid")

    #: Entry ids, first to last. Entries left out follow in their places.
    ids: list[str]


class MenuChildrenIn(Schema):
    model_config = ConfigDict(extra="forbid")

    #: The items to keep under the entry, in order; null keeps every item it offers.
    ids: list[str] | None
