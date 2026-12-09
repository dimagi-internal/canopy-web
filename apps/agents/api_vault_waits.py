"""/api/vault-waits — the vaults a person waits in until someone confirms their new vault key.

A keeper never passes a vault's key on to a person whose vault key changed
(`credentials/keeper_refusals.py`); a person who manages the vault must, and their grant
is the confirmation. These reads list every such vault for one person, for the confirm
page (`/w/<ws>/people/<id>/confirm-vault-key`) and the person's own settings. Display
only: granting is the vaults' own zero-knowledge routes, from the browser.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from django.http import HttpRequest
from ninja import Router

from apps.api.auth import session_auth
from apps.api.errors import TYPE_NOT_FOUND, ProblemError
from apps.api.route_gates import gate
from apps.workspaces import links as wslinks
from apps.workspaces import services as wsvc

from .credentials import keeper_refusals
from .schemas import PersonVaultWaitsOut

router = Router(auth=session_auth, tags=["agents"])


def _out(person, rows: list[dict], workspace: str | None) -> PersonVaultWaitsOut:
    key = keeper_refusals.person_key(person)
    ws = workspace or (rows[0]["workspace"] if rows else None)
    return PersonVaultWaitsOut(
        user_id=person.pk, email=person.email or "", name=person.get_full_name() or "",
        key_jkt=key["jkt"], key_changed_at=key["key_changed_at"], replaced=key["replaced"], key_setup=key["setup"],
        confirm_url=(wslinks.scoped_url_or_none(ws, keeper_refusals.confirm_path(person.pk)) or "") if ws else "",
        vaults=rows)


# Static before `{user_id}`, so "mine" is never read as an id.
@router.get("/vault-waits/mine", response=PersonVaultWaitsOut,
            summary="The vaults I wait in until someone confirms my new vault key")
@gate("self")
def my_vault_waits(request: HttpRequest) -> PersonVaultWaitsOut:
    """Every vault you are a member of and still wait in because your vault key changed
    (a keeper refused it, or you started over with a new key), in every organisation you
    are in, with who can let you in. `confirm_url` is the page to send one of them."""
    me = request.user
    rows = wsvc.each_organisation(
        request, lambda: keeper_refusals.person_waits(me, me, wsvc.request_workspace_slugs(request)))
    return _out(me, rows, getattr(request, "workspace_slug", None))


@router.get("/vault-waits/{user_id}", response=PersonVaultWaitsOut,
            summary="The vaults a person waits in until their new vault key is confirmed")
# a member of the workspace asked about; vaults listed only to someone who manages one of them
@gate("member", "vault-admin")
def person_vault_waits(request: HttpRequest, user_id: int) -> PersonVaultWaitsOut:
    """For the confirm page: the person, their current vault key's thumbprint and when it
    was made, and each vault (in this workspace and below) they wait in because it
    changed, with the key keepers had pinned for them, whether you can grant it now, and
    who can. You see the vaults you are a member of, and only if you manage at least one
    of them (else none); the person sees all of theirs. 404 for someone who is not in a
    workspace you can read."""
    scope = wsvc.request_workspace_slugs(request)
    person = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if person is None or (person.pk != request.user.pk and not (wsvc.user_workspace_slugs(person) & scope)):
        raise ProblemError(404, "Not found", detail="no such person", type_=TYPE_NOT_FOUND)
    rows = keeper_refusals.person_waits(person, request.user, scope)
    if person.pk != request.user.pk and not any(r["manages"] for r in rows):
        rows = []
    return _out(person, rows, getattr(request, "workspace_slug", None))
