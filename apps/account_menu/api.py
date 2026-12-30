"""`/api/account-menu/`: the menu behind a person's picture (`services`). Every entry is handled the same way,
whatever app offered it.

Every route is the person's own: an agent acting for them (a turn's token, an agent's login) is refused, and
`harness.act_as.PERSON_ONLY` keeps an act-as permission off the writes."""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.never_act_as import refuses_act_as
from apps.api.route_gates import gate
from apps.contacts import people
from apps.tokens import kinds

from . import services
from .schemas import (
    AccountMenuEntryOut,
    AccountMenuOut,
    MenuAvailableOut,
    MenuChildrenIn,
    MenuEntryChildOut,
    MenuEntryChildrenOut,
    MenuOrderIn,
)

router = Router(auth=session_auth, tags=["account-menu"])


@refuses_act_as("only the person may do this, as themselves")
def _the_person_themself(request: HttpRequest) -> None:
    """What sits in a person's menu is theirs to choose: never an agent acting for them."""
    if kinds.speaks_for_a_turn(request) or people.agent_of_login(request.user) is not None:
        raise HttpError(403, "Only the person may do this")


def _child(c) -> dict:
    return {"id": c.id, "label": c.label, "path": c.path}


def _menu(request: HttpRequest) -> AccountMenuOut:
    return AccountMenuOut(items=[
        AccountMenuEntryOut(id=e.offer.id, label=e.offer.label, path=e.offer.path, source=e.offer.source,
                            group=e.offer.group, children=[_child(c) for c in e.children],
                            child_menu=e.offer.child_menu, choosable=len(e.offer.children) > 1, chosen=e.chosen)
        for e in services.entries(request)])


def _refused(exc: services.Refused) -> HttpError:
    return HttpError(exc.status, str(exc))


def _do(request: HttpRequest, change) -> AccountMenuOut:
    _the_person_themself(request)
    try:
        change()
    except services.Refused as exc:
        raise _refused(exc) from exc
    return _menu(request)


@router.get("/", response=AccountMenuOut, summary="Your account menu")
@gate("self")
def get_account_menu(request: HttpRequest) -> AccountMenuOut:
    """Your menu, in your order: each entry with the items you keep under it."""
    return _menu(request)


@router.get("/available/", response=list[MenuAvailableOut], summary="Everything you can have in your menu")
@gate("self")
def list_menu_available(request: HttpRequest) -> list[MenuAvailableOut]:
    """What canopy's apps offer and every workspace app you can open, in every workspace you are in, each saying
    whether it is in your menu now."""
    return [MenuAvailableOut(id=a.offer.id, label=a.offer.label, source=a.offer.source, group=a.offer.group,
                             in_menu=a.in_menu) for a in services.available(request)]


@router.put("/order", response=AccountMenuOut, summary="Arrange your account menu")
@gate("self", setting=True)
def set_account_menu_order(request: HttpRequest, payload: MenuOrderIn) -> AccountMenuOut:
    """Entry ids, first to last; anything left out follows in its place. Answers with the menu."""
    return _do(request, lambda: services.reorder(request, payload.ids))


@router.put("/entries/{entry_id}", response={200: AccountMenuOut, **refusals(403, 404)},
            summary="Put something in your menu")
@gate("self", setting=True)
def add_menu_entry(request: HttpRequest, entry_id: str) -> AccountMenuOut:
    """An id from `available/`; it goes last. Again is a no-op. Answers with the menu."""
    return _do(request, lambda: services.add(request, entry_id))


@router.delete("/entries/{entry_id}", response={200: AccountMenuOut, **refusals(403, 404)},
               summary="Take something out of your menu")
@gate("self", setting=True)
def remove_menu_entry(request: HttpRequest, entry_id: str) -> AccountMenuOut:
    """Only for something you may have (anything else is the same 404); one not in your menu is a no-op."""
    return _do(request, lambda: services.remove(request, entry_id))


@router.get("/entries/{entry_id}/children", response={200: MenuEntryChildrenOut, **refusals(404)},
            summary="What an entry in your menu offers under it")
@gate("self")
def list_menu_entry_children(request: HttpRequest, entry_id: str) -> MenuEntryChildrenOut:
    """Every item the entry offers (an app's pages, an assistant's agents), each saying whether you keep it."""
    try:
        offer, kids = services.children(request, entry_id)
    except services.Refused as exc:
        raise _refused(exc) from exc
    return MenuEntryChildrenOut(id=offer.id, label=offer.label,
                                children=[MenuEntryChildOut(**_child(c), shown=on) for c, on in kids])


@router.put("/entries/{entry_id}/children", response={200: AccountMenuOut, **refusals(403, 404, 422)},
            summary="Choose what shows under an entry")
@gate("self", setting=True)
def set_menu_entry_children(request: HttpRequest, entry_id: str, payload: MenuChildrenIn) -> AccountMenuOut:
    """The items to keep under it, in order; null keeps every item it offers. Answers with the menu."""
    return _do(request, lambda: services.choose(request, entry_id, payload.ids))
