"""The menu behind a person's picture: ONE ordered list of entries the person chose from what apps offer
(docs/architecture/account-menu.md). Every entry is treated alike, whatever app offered it: added, ordered, removed and
configured (which of its items show under it) the same way. What an app offers is `providers`; this module never
asks which provider an offer came from."""
from __future__ import annotations

from dataclasses import dataclass

from django.db import transaction

from .models import AccountMenu
from .providers import Child, Offer, offers


class Refused(Exception):  # noqa: N818 — the same name as the other apps' services.Refused
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Entry:
    """An entry as the menu draws it: its offer, with the items the person keeps under it."""
    offer: Offer
    children: tuple[Child, ...]
    #: Whether the person narrowed which items show (`show` is not null).
    chosen: bool


@dataclass(frozen=True)
class Available:
    offer: Offer
    in_menu: bool


def _record(user) -> AccountMenu:
    return AccountMenu.objects.filter(user=user).first() or AccountMenu(user=user, entries=[])


def _shown(offer: Offer, show: list | None) -> tuple[Child, ...]:
    if show is None:
        return offer.children
    by_id = {c.id: c for c in offer.children}
    return tuple(by_id[i] for i in show if i in by_id)


def entries(request) -> list[Entry]:
    """The person's menu, in their order: each entry whose offer still stands, with the items they keep under it."""
    offered = offers(request)
    out = []
    for e in _record(request.user).entries:
        offer = offered.get(e["id"])
        if offer is not None:
            out.append(Entry(offer, _shown(offer, e.get("show")), e.get("show") is not None))
    return out


def available(request) -> list[Available]:
    """Everything the person may have in their menu, saying whether it is there now."""
    inside = {e["id"] for e in _record(request.user).entries}
    return [Available(o, o.id in inside) for o in offers(request).values()]


def _offer(request, entry_id: str) -> Offer:
    offer = offers(request).get(entry_id)
    if offer is None:
        raise Refused(404, "nothing you can have in your menu has that id")
    return offer


def _save(user, entries_: list[dict]) -> None:
    with transaction.atomic():
        AccountMenu.objects.update_or_create(user=user, defaults={"entries": entries_})


def add(request, entry_id: str) -> None:
    """Put an offer in the menu, last. Only one the person may have (anything else is the same 404, never a write);
    again is a no-op."""
    _offer(request, entry_id)
    rec = _record(request.user)
    if not any(e["id"] == entry_id for e in rec.entries):
        _save(request.user, [*rec.entries, {"id": entry_id, "show": None}])


def remove(request, entry_id: str) -> None:
    """Take an entry out. Only one the person may have; one not in the menu is a no-op."""
    _offer(request, entry_id)
    rec = _record(request.user)
    _save(request.user, [e for e in rec.entries if e["id"] != entry_id])


def reorder(request, ids: list[str]) -> None:
    """Keep the menu in this order: the ids given first, then any entry left out, in its place."""
    rec = _record(request.user)
    by_id = {e["id"]: e for e in rec.entries}
    first = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
    _save(request.user, first + [e for e in rec.entries if e["id"] not in set(ids)])


def children(request, entry_id: str) -> tuple[Offer, list[tuple[Child, bool]]]:
    """Every item an entry in the menu offers, each saying whether the person keeps it."""
    offer = _offer(request, entry_id)
    e = next((e for e in _record(request.user).entries if e["id"] == entry_id), None)
    if e is None:
        raise Refused(404, "that isn't in your menu")
    kept = {c.id for c in _shown(offer, e.get("show"))}
    return offer, [(c, c.id in kept) for c in offer.children]


def choose(request, entry_id: str, ids: list[str] | None) -> None:
    """Which items an entry keeps under it, in order; None goes back to every item it offers. Only items it offers."""
    offer, _ = children(request, entry_id)
    if ids is not None:
        known = {c.id for c in offer.children}
        if missing := [i for i in ids if i not in known]:
            raise Refused(422, f"not offered under {offer.label}: {', '.join(missing)}")
        ids = list(dict.fromkeys(ids))
    rec = _record(request.user)
    _save(request.user, [{**e, "show": ids} if e["id"] == entry_id else e for e in rec.entries])
