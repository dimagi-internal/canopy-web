"""`/api/account-menu/`: the menu behind a person's picture, one list every kind of app adds to (`services`).

Every route is the person's own: an agent acting for them (a turn's token, an agent's login) is refused, and
`harness.act_as.PERSON_ONLY` keeps an act-as permission off the writes."""
from __future__ import annotations

from dataclasses import asdict

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.contacts import people
from apps.local_apps import services as local_apps
from apps.tokens import kinds

from . import services
from .schemas import AccountMenuOut, MenuAgentsIn, MenuAgentsOut, MenuAvailableOut, MenuOrderIn

router = Router(auth=session_auth, tags=["account-menu"])


def _the_person_themself(request: HttpRequest) -> None:
    """What sits in a person's menu, and which agents it opens, is theirs to choose: never an agent acting for them."""
    if kinds.speaks_for_a_turn(request) or people.agent_of_login(request.user) is not None:
        raise HttpError(403, "Only the person may do this")


def _menu(request: HttpRequest) -> AccountMenuOut:
    return AccountMenuOut(items=[asdict(e) for e in services.entries(request)])


def _do(request: HttpRequest, change) -> AccountMenuOut:
    _the_person_themself(request)
    try:
        change()
    except services.Refused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    return _menu(request)


@router.get("/", response=AccountMenuOut, summary="Your account menu")
@gate("self")
def get_account_menu(request: HttpRequest) -> AccountMenuOut:
    """Everything in the menu behind your picture, in your order: the items your local apps add (the ones you turned
    on), and the workspace apps you added, from any workspace, each with its pages beneath it."""
    return _menu(request)


@router.put("/order", response=AccountMenuOut, summary="Arrange your account menu")
@gate("self", setting=True)
def set_account_menu_order(request: HttpRequest, payload: MenuOrderIn) -> AccountMenuOut:
    """Entry ids, first to last; anything left out follows in its default place. Answers with the menu."""
    return _do(request, lambda: services.reorder(request, payload.ids))


@router.get("/available/", response=list[MenuAvailableOut], summary="Everything you can have in your menu")
@gate("self")
def list_menu_available(request: HttpRequest) -> list[MenuAvailableOut]:
    """Every item your local apps offer, and every workspace app you can open in every workspace you are in, each
    saying whether it is in your menu now. Put one in or take it out with `PUT`/`DELETE /entries/{id}`."""
    return [MenuAvailableOut(**asdict(a)) for a in services.available(request)]


@router.put("/entries/{entry_id}", response={200: AccountMenuOut, **refusals(403, 404)},
            summary="Put something in your menu")
@gate("self", setting=True)
def add_menu_entry(request: HttpRequest, entry_id: str) -> AccountMenuOut:
    """An id from `available/`: a local app's item (switched on in that app, on every computer that has it) or a
    workspace app you can open. Changes only your menu; again is a no-op. Answers with the menu."""
    return _do(request, lambda: services.set_in_menu(request.user, entry_id, True))


@router.delete("/entries/{entry_id}", response={200: AccountMenuOut, **refusals(403, 404)},
               summary="Take something out of your menu")
@gate("self", setting=True)
def remove_menu_entry(request: HttpRequest, entry_id: str) -> AccountMenuOut:
    """The reverse of `PUT`. A workspace app must be one you can open (anything else is the same 404); one that is
    not in your menu is a no-op. Answers with the menu."""
    return _do(request, lambda: services.set_in_menu(request.user, entry_id, False))


@router.get("/agents/", response=MenuAgentsOut, summary="Agents an account-menu item may list")
@gate("self")
def list_account_menu_agents(request: HttpRequest) -> MenuAgentsOut:
    """Every agent you may use, to choose which ones an agent item lists."""
    return MenuAgentsOut(agents=local_apps.usable_agents(request.user))


@router.put("/local/{app}/{item}/agents", response={200: AccountMenuOut, **refusals(403, 404, 422)},
            summary="Choose the agents a menu item lists")
@gate("self", setting=True)
def set_account_menu_agents(request: HttpRequest, app: str, item: str, payload: MenuAgentsIn) -> AccountMenuOut:
    """Which agents one of your local apps' items lists, in order. An empty list goes back to every agent you may
    use."""
    return _do(request, lambda: services.choose_agents(request.user, app, item,
                                                       [(a.workspace, a.slug) for a in payload.agents]))
