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
from .schemas import AccountMenuOut, AddableAppOut, MenuAgentsIn, MenuAgentsOut, MenuOrderIn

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


@router.get("/workspace-apps/", response=list[AddableAppOut], summary="Workspace apps you can add to your menu")
@gate("self")
def list_addable_workspace_apps(request: HttpRequest) -> list[AddableAppOut]:
    """Every workspace app you can open, in every workspace you are in, and whether it is in your menu."""
    return [AddableAppOut(workspace=i.workspace_id, workspace_name=i.workspace.display_name or i.workspace_id,
                          key=i.key, name=i.name, in_menu=inside) for i, inside in services.addable_apps(request)]


@router.put("/workspace-apps/{workspace}/{key}", response={200: AccountMenuOut, **refusals(403, 404)},
            summary="Add a workspace app to your menu")
@gate("self", setting=True)
def add_workspace_app_to_menu(request: HttpRequest, workspace: str, key: str) -> AccountMenuOut:
    """Any app you can open (an app member's own app included). Changes only your menu; again is a no-op."""
    return _do(request, lambda: services.add_app(request.user, workspace, key))


@router.delete("/workspace-apps/{workspace}/{key}", response={200: AccountMenuOut, **refusals(403, 404)},
               summary="Take a workspace app out of your menu")
@gate("self", setting=True)
def remove_workspace_app_from_menu(request: HttpRequest, workspace: str, key: str) -> AccountMenuOut:
    """Only for an app you can open (anything else is the same 404 as adding it); one that is not in your menu is a
    no-op. An app you lost access to has already left your menu."""
    return _do(request, lambda: services.remove_app(request.user, workspace, key))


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
