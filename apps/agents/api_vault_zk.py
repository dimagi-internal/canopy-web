"""/api/agents/{slug}/vault/zk… — the zero-knowledge vault: its state, the first key, values, grants, pins and rotation.

Formats: `docs/vault/zk-v1/`. canopy-web only shape-checks and stores; the browser and the canopy CLI
do every encryption (`apps/agents/credentials/zk.py`). Who may write: `vault_gates`.
"""
from __future__ import annotations

import logging

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import (
    refusals,
    TYPE_FORBIDDEN,
    ProblemError,
)
from apps.api.route_gates import gate
from apps.passkeys import stepup

from . import services
from .credentials import (
    vault_keeper,
    vault_members,
    zk,
    zk_endorse,
)
from .gates import (
    agent_for_admin,
    agent_for_read,
)
from .route_refusals import zk_problem
from .schemas import (
    VaultKeeperPinsIn,
    VaultKeeperPinsOut,
    ZkEnableIn,
    ZkMyWrapsOut,
    ZkRotateIn,
    ZkStateOut,
    ZkValuesIn,
    ZkValuesOut,
    ZkWrapsIn,
)
from .vault_gates import agent_vault, zk_admin

logger = logging.getLogger(__name__)

router = Router(auth=session_auth, tags=["agents"])

# ---- zero-knowledge vault (Canopy Vault Phase 2) ------------------
# Formats: docs/vault/zk-v1/zk_v1_reference.py. canopy-web only shape-checks and
# stores; the browser and the canopy CLI do every encryption (apps/agents/credentials/zk.py).
# Owner/admin only. Writes from a browser need a passkey step-up; a token held
# by an admin may enable, set values, grant and rotate (the canopy CLI acts as
# its device). There is no turning it off: the agent vault has no other mode.


def _zk_state(agent, *, include_values: bool = False) -> ZkStateOut:

    return ZkStateOut(**zk.state(agent, include_values=include_values),
                      pins=vault_keeper.pins_of(vault_members.vault_for_agent(agent)))


#: A value sealed to recipients rather than under the vault key: what converting re-encrypts.
SEALED_PREFIXES = ("zks1:", "zks2:", "zks3:")


@router.get("/{slug}/vault/zk", response=ZkStateOut,
            summary="Zero-knowledge state: kv, wraps, and who still needs one")
# zero-knowledge vault (apps/agents/credentials/zk.py): browser writes need a passkey step-up
# wraps are public; ?values= ciphertext, read-logged
@gate("agent-admin", step_up="zk1: ciphertext only, which canopy-web cannot open")
def get_agent_zk_state(request: HttpRequest, slug: str, values: bool = False,
                       sealed_only: bool = False) -> ZkStateOut:
    """`pending` lists active device keys (with an ECDH key) on runners this
    agent's resolve accepts, and current agent admins with a vault key, that
    hold no wrap at the current `kv` — each with the public key to wrap to.
    `wraps` are public data. `?values=true` adds the `zk1:` ciphertexts (what
    rotate and turn-off need), and records a read of each. With `sealed_only=true`
    it adds only the values sealed to recipients (`zks1`/`zks2`/`zks3`: what converting
    them under the vault key re-encrypts), and records a read of those alone."""
    agent = agent_for_admin(request, slug)
    if values and request.user.pk not in vault_members.agent_member_ids(agent):
        # An agent admin who is not a member of its vault (the link was removed)
        # may still hold an old copy of the key: the ciphertext goes to members only.
        raise ProblemError(403, "Not a vault member", type_=TYPE_FORBIDDEN,
                           detail=f"You are not a member of {agent.slug}'s vault; a manager of the vault must add you.",
                           members={"error": "not_a_vault_member"})
    out = _zk_state(agent, include_values=values)
    if values and sealed_only and out.values:
        out.values = {name: v for name, v in out.values.items() if v.startswith(SEALED_PREFIXES)}
    if values and out.values:
        services.record_credential_reads(agent, list(out.values), user=request.user, via="zk-state")
    return out


@router.post("/{slug}/vault/zk/enable", response={200: ZkStateOut, **refusals(422)},
             summary="Turn on zero-knowledge: wraps + every value as ciphertext, atomically")
@gate("agent-admin", "vault-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def enable_agent_zk(request: HttpRequest, slug: str, payload: ZkEnableIn) -> ZkStateOut:
    """`{kv: 1, wraps: [{kind, target, wrap}], values: [{name, value_zk}]}`.
    Needs exactly one `recovery` wrap and a wrap the caller can open (their
    member wrap, or a device wrap on a runner they own — the CLI enabling as
    its device; the owner's member wrap can be granted later). `values` must cover every stored credential,
    re-encrypted under the new vault key. Errors are problem+json with an `error` code.
    Wraps that do not start the vault key at kv 1, or do not cover its readers, are a 422."""

    agent = zk_admin(request, slug)
    try:
        zk.enable(agent, kv=payload.kv, wraps=payload.wraps, values=payload.values, user=request.user)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    agent.refresh_from_db()
    return _zk_state(agent)


@router.put("/{slug}/vault/zk/values", response=ZkValuesOut,
            summary="Set zero-knowledge values (ciphertext) at the current kv")
@gate("agent-admin", "vault-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def set_agent_zk_values(request: HttpRequest, slug: str, payload: ZkValuesIn) -> ZkValuesOut:
    """Non-clobbering upsert of `{name, value_zk}`. A `kv` other than the
    current one is 409 `zk_kv_mismatch` (the vault key was rotated)."""

    agent = zk_admin(request, slug)
    try:
        names = zk.set_values(agent, kv=payload.kv, values=payload.values, user=request.user)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    # Storing a value is declaring it: the caller is the agent's owner or admin.
    services.declare_credential_names(agent, names)
    return ZkValuesOut(kv=payload.kv, names=names)


@router.post("/{slug}/vault/zk/wraps", response=ZkStateOut,
             summary="Grant: wrap the vault key to pending devices or admins")
@gate("agent-admin", "vault-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def add_agent_zk_wraps(request: HttpRequest, slug: str, payload: ZkWrapsIn) -> ZkStateOut:
    """`{kv, wraps: [{kind: device|member, target, wrap}]}`. A device target is
    an ACTIVE key with an ECDH key on a runner this agent routes to, working for
    a member of the agent's vault; a member target is a member of the agent's
    vault with a vault key. Replaces that target's
    wrap at this kv. The recovery wrap is set only by enable and rotate."""

    agent = zk_admin(request, slug)
    try:
        zk.add_wraps(agent, kv=payload.kv, wraps=payload.wraps, user=request.user)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    if payload.endorsements:
        try:
            zk_endorse.add(agent, user=request.user, items=payload.endorsements, own_machines_only=False)
        except zk_endorse.ZkError:
            logger.warning("grant on %s: its endorsements did not verify; the grant stands", slug)
    return _zk_state(agent)


@router.post("/{slug}/vault/zk/wraps/mine", response=ZkMyWrapsOut,
             summary="Give your own approved machine the vault key, from your own copy")
# self: a member of the agent's vault, for their OWN machines only; browser: + step-up.
@gate("self", setting=True, step_up=True)
def add_my_device_zk_wraps(request: HttpRequest, slug: str, payload: ZkWrapsIn) -> ZkMyWrapsOut:
    """`{kv, wraps: [{kind: device, target, wrap}]}`: device wraps, each to a machine of
    yours this agent waits on, made in your browser from your own copy of the vault key.
    You must hold that copy (409 `zk_no_copy`); a machine that is not yours is 403
    `zk_not_your_machine`, and one that already holds a copy is 409 `zk_not_pending`."""

    agent = agent_for_read(request, slug)
    if vault_members.role_of(vault_members.vault_for_agent(agent), request.user) is None:
        raise HttpError(403, "this action requires a member of this agent's vault")
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    try:
        n = zk.add_own_device_wraps(agent, kv=payload.kv, wraps=payload.wraps, user=request.user)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return ZkMyWrapsOut(granted=n)


@router.put("/{slug}/vault/zk/pins", response={200: VaultKeeperPinsOut, **refusals(422)},
            summary="Record the keys a vault owner or admin just granted to, for the keepers")
@gate("vault-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def put_agent_zk_pins(request: HttpRequest, slug: str, payload: VaultKeeperPinsIn) -> VaultKeeperPinsOut:
    """`{kv, expected_version, value}`: the keepers' record, re-encrypted under the
    vault key with the people the caller just granted to. Granting someone is how an
    owner or admin confirms their key — a first one, or one they started over with —
    so keepers trust it from then on. 409 `keeper_pins_stale`: read again, merge.
    422 `zk_invalid_shape`: `value` is not a value sealed under the vault key."""

    _, vault = agent_vault(request, slug, manage=True)
    try:
        return VaultKeeperPinsOut(**vault_keeper.store_pins(
            vault, kv=payload.kv, expected_version=payload.expected_version, value=payload.value))
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc


def _executor(request) -> str:
    """Who ran a rotation, for a rotation campaign's record."""
    return f"{'browser' if stepup.is_browser(request) else 'client'}:{request.user.email}"


@router.post("/{slug}/vault/zk/rotate", response=ZkStateOut,
             summary="Rotate the vault key: replace every wrap and value atomically")
@gate("agent-admin", "vault-admin", setting=True, step_up=True)  # browser: + step-up; token allowed
def rotate_agent_zk(request: HttpRequest, slug: str, payload: ZkRotateIn) -> ZkStateOut:
    """`{new_kv: kv + 1, wraps, values}`. Every target holding a wrap now that
    still qualifies must get one at `new_kv` (422 `zk_rewrap_required`
    otherwise); a revoked device or a removed member is simply left out. A fresh
    recovery wrap and a wrap the caller can open are required, and `values`
    must cover every stored credential."""

    agent = zk_admin(request, slug)
    try:
        zk.rotate(agent, new_kv=payload.new_kv, wraps=payload.wraps, values=payload.values,
                  user=request.user, executed_by=_executor(request))
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    agent.refresh_from_db()
    return _zk_state(agent)


