"""/api/agents/{slug}/vault/mints/{id} — an agent storing what canopy-web made for it.

canopy-web made a value at the agent's request (a test person's token, its own login rotated)
and locked it to the one machine that asked (`credentials/agent_mints.py`). That machine stores
it here, `zk1` under the agent's vault key, or gives it up. Only the login that asked, from the
machine it was locked to (its device proof), once. The `canopy` CLI does this inside the
command that asked (`canopy test-person create`, `canopy agent rotate-own-login`).
"""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router, Status

from apps.api.auth import session_auth
from apps.api.errors import ProblemError
from apps.api.route_gates import gate

from .credentials import agent_mints, zk
from .gates import agent_for_read
from .route_refusals import zk_problem
from .schemas import AgentVaultMintStoreIn, AgentVaultMintStoreOut

router = Router(auth=session_auth, tags=["agents"])


def _refused(exc: agent_mints.MintRefused) -> ProblemError:
    return ProblemError(exc.status, "Not stored", detail=str(exc), members={"error": exc.code or "refused"})


def _bearer(request: HttpRequest) -> None:
    if not getattr(request, "auth_method", None):
        raise ProblemError(403, "A bearer token is required", detail="a value is stored by the machine it was "
                           "locked to, never from a browser", members={"error": "bearer_required"})


@router.put("/{slug}/vault/mints/{mint_id}", response=AgentVaultMintStoreOut,
            summary="Store a value canopy-web made for this agent, encrypted under its vault key")
# the login that asked for the value (the agent's own, or an admin who named it), proved by the
# device it was locked to: agent_mints.store. Bearer only; the value is ciphertext.
@gate("agent-login", "agent-admin", setting=True, step_up="bearer and device proof only; zk1 ciphertext")
def store_agent_vault_mint(request: HttpRequest, slug: str, mint_id: uuid.UUID,
                           payload: AgentVaultMintStoreIn) -> AgentVaultMintStoreOut:
    """`{kv, value_zk}`: the value of mint `mint_id`, `zk1` under the agent's vault key at the
    current `kv` (409 `zk_kv_mismatch` otherwise). Once (409 `mint_closed`), before it expires
    (409 `mint_expired`), by the login that asked (404 otherwise), with the device proof of the
    machine it was locked to (403 `foreign_device`). Add-only (409 `already_set`) unless the
    value replaces (the agent's own login, whose rotation takes effect now: the old token works
    24 h more). The `canopy` CLI calls this itself."""
    _bearer(request)
    agent = agent_for_read(request, slug)
    try:
        m, detail = agent_mints.store(agent, mint_id, request=request, kv=payload.kv, value_zk=payload.value_zk)
    except agent_mints.MintRefused as exc:
        raise _refused(exc) from exc
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return AgentVaultMintStoreOut(name=m.name, kv=payload.kv, stored_at=m.stored_at, detail=detail)


@router.delete("/{slug}/vault/mints/{mint_id}", response={204: None},
               summary="Give up a value canopy-web made for this agent: what it made is undone")
# the login that asked: agent_mints.abandon
@gate("agent-login", "agent-admin", setting=True)
def abandon_agent_vault_mint(request: HttpRequest, slug: str, mint_id: uuid.UUID) -> Status:
    """The machine could not store it: its token is revoked now (a test person made for it is
    removed; a rotation is recorded failed and the current login stays). A value already stored
    or undone: nothing to do. The `canopy` CLI calls this when storing fails."""
    _bearer(request)
    agent = agent_for_read(request, slug)
    try:
        agent_mints.abandon(agent, mint_id, request=request)
    except agent_mints.MintRefused as exc:
        raise _refused(exc) from exc
    return Status(204, None)
