"""/api/vault-grants/mine — every vault I manage where someone or some machine waits for its key.

The read behind the one-passkey "Grant every pending" page (`/settings/vault-grants`): each
vault, across every organisation I am in, whose pending targets are not empty, with
whether I can grant them now and, if not, why and who can. Display only: the browser
grants through each vault's own zero-knowledge routes, exactly as its Grant pending does.
"""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.workspaces import services as wsvc

from .credentials import grant_waits
from .schemas import MyVaultGrantsOut

router = Router(auth=session_auth, tags=["agents"])


@router.get("/vault-grants/mine", response=MyVaultGrantsOut,
            summary="Every vault I manage where someone or some machine waits for its key")
@gate("self")
def my_vault_grants(request: HttpRequest) -> MyVaultGrantsOut:
    """Each agent vault and workspace vault with a key that you own or administer and
    whose pending targets are not empty, in every organisation you are in. `pending` is
    exactly what that vault's Grant pending wraps to. `can_grant` is true when you hold a
    copy of its current key and may write it; otherwise `reason` says why ("no_copy",
    "not_agent_admin") and `granters` who can."""
    me = request.user
    rows = wsvc.each_organisation(request, lambda: grant_waits.my_grants(me, wsvc.request_workspace_slugs(request)))
    rows.sort(key=lambda r: (r["kind"] != "agent", r["name"].lower()))
    return MyVaultGrantsOut(vaults=rows)
