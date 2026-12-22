"""/api/harness/runners/{runner_id}/vault-keeper — the keeper's two calls
(`credentials/vault_keeper.py`).

Under the runner's own path, so the box's runner token reaches them
(`apps/harness/runner_auth.py`), and in the agents app because what they answer is
the agents' vaults. Mounted at `/harness` by the composition root.
"""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.harness import fleet_vouches
from apps.harness.runner_queries import runner_or_404

from .credentials import accounts, delegations, keeper_refusals, licenses, vault_keeper, vault_members, zk
from .models import Agent, Vault
from .route_refusals import zk_problem
from .schemas import (
    DelegatedResealIn,
    DelegatedResealOut,
    FleetVouchIn,
    FleetVouchOut,
    RunnerDelegatedCheckIn,
    RunnerDelegatedCheckOut,
    VaultKeeperGrantOut,
    VaultKeeperOut,
    VaultKeeperPinsIn,
    VaultKeeperPinsOut,
    VaultKeeperRefusalsIn,
    VaultKeeperRefusalsOut,
    VaultKeeperRotateIn,
    VaultKeeperRotationReportIn,
    ZkWrapsIn,
)

router = Router(auth=session_auth, tags=["agents"])


@router.get("/runners/{runner_id}/vault-keeper", response=VaultKeeperOut,
            summary="Who is waiting for a vault key this runner holds")
@gate("runner", step_up="runner protocol: a box's own token; the values are ciphertext only machines open")
def get_vault_keeper_work(request: HttpRequest, runner_id: uuid.UUID) -> VaultKeeperOut:
    """For every zero-knowledge agent whose CURRENT vault key this box holds and
    someone is waiting for: its own wrap, the pending targets (vault members, and
    machines whose person is a member), and the endorsements to check them against.
    The box decides whom to trust; canopy-web only lists."""

    runner = runner_or_404(request, runner_id)
    # Every vault and delegated entry asks the same owners' licenses of their boxes, and
    # each vault's members from several rules.
    with licenses.read_once(), vault_members.read_once():
        return VaultKeeperOut(agents=vault_keeper.work(runner), delegated=accounts.keeper_work(runner),
                              fleet_vouches=fleet_vouches.wanted(runner))


@router.put("/runners/{runner_id}/vault-keeper/fleet-vouches/{charter_id}", response=FleetVouchOut,
            summary="A fleet machine's proof, to whoever approved the fleet, that an RSA key is the fleet's")
@gate("runner", kind="runner-protocol")  # the box's runner token; a proof only the approver's browser can check
def put_fleet_vouch(request: HttpRequest, runner_id: uuid.UUID, charter_id: uuid.UUID,
                    payload: FleetVouchIn) -> FleetVouchOut:
    """`{rsa_kid, mac}` for one of the fleet approvals the work listed (`fleet_vouches`). Taken only
    from a machine of that fleet holding the key the approval names, for the fleet's current RSA key.
    A later one replaces it. It approves
    nothing: it lets the approver's browser confirm the key before they sign."""
    runner = runner_or_404(request, runner_id)
    if not fleet_vouches.store(runner, charter_id, rsa_kid=payload.rsa_kid, mac=payload.mac):
        raise HttpError(404, "no fleet approval of this machine's key wants that")
    return FleetVouchOut(stored=True)


@router.put("/runners/{runner_id}/vault-keeper/refusals", response=VaultKeeperRefusalsOut,
            summary="The people this keeper would not pass a vault's key on to, and why")
# the box's runner token, or its owner; a report that only changes what pages say
@gate("runner", kind="runner-protocol")
def put_vault_keeper_refusals(request: HttpRequest, runner_id: uuid.UUID,
                              payload: VaultKeeperRefusalsIn) -> VaultKeeperRefusalsOut:
    """`{refusals: [{vault, user_id, reason, pinned_jkt, current_jkt}]}`: this runner's
    WHOLE current set of people it refused (an empty list clears it). `vault` is how its
    work names the vault: an agent's slug, or a workspace vault's `vault:<uuid>`. `reason`
    is `key_changed` or `pin_conflict`. Kept only for vaults this box keeps now and people
    that exist; anything else is dropped silently. For display only: the vault's pages, the
    person's settings and the holders' email then say an admin must confirm the new key.
    Never changes who may hold a copy."""

    runner = runner_or_404(request, runner_id)
    # Working out which vaults this box keeps asks each one's members and licenses, as the
    # GET does: read once. The only write is the refusal rows, after those reads.
    with licenses.read_once(), vault_members.read_once():
        n = keeper_refusals.store(runner, [r.model_dump() for r in payload.refusals])
    return VaultKeeperRefusalsOut(stored=n)


@router.put("/runners/{runner_id}/vault-keeper/{slug}/delegated/{name}", response=DelegatedResealOut,
            summary="A keeper re-seals a delegated credential it holds for a machine that was waiting")
# the box's runner token, or its owner
@gate("runner", setting=True,
      step_up="runner protocol: a box's own token; the value is ciphertext only machines open")
def put_delegated_reseal(request: HttpRequest, runner_id: uuid.UUID, slug: str, name: str,
                         payload: DelegatedResealIn) -> DelegatedResealOut:
    """`{value_zk, expect}`: the credential re-sealed to the machines that run the agent.
    Refused unless this box held it and still runs the agent (403 `zk_not_a_holder`), for
    any recipient that is not one of those machines or the person it came from (422), for
    one that drops a machine that held it (422), and when it changed since the box read it
    (409 `zk_value_changed`)."""

    runner = runner_or_404(request, runner_id)
    agent = Agent.objects.filter(slug=slug).first()
    if agent is None:
        raise zk_problem(zk.ZkError(404, "not_found", "no such agent"))
    try:
        machines = accounts.reseal(agent, name, value_zk=payload.value_zk, expect=payload.expect,
                                   runner=runner)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return DelegatedResealOut(machines=machines)


@router.post("/runners/{runner_id}/vault-keeper/{slug}/wraps", response=VaultKeeperGrantOut,
             summary="A keeper's copies of an agent's vault key, for whoever was waiting")
@gate("runner", setting=True)  # the box's runner token, or its owner
def post_vault_keeper_wraps(request: HttpRequest, runner_id: uuid.UUID, slug: str,
                            payload: ZkWrapsIn) -> VaultKeeperGrantOut:
    """`{kv, wraps}`. Refused (403 `zk_not_a_holder`) unless this box holds the
    agent's current vault key, and (409 `zk_not_pending`) for any target that is not
    waiting — a keeper only adds copies, never replaces one."""

    runner = runner_or_404(request, runner_id)
    try:
        n = vault_keeper.grant(runner, slug, kv=payload.kv, wraps=payload.wraps)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return VaultKeeperGrantOut(granted=n)


@router.post("/runners/{runner_id}/vault-keeper/vaults/{vault_id}/wraps", response=VaultKeeperGrantOut,
             summary="A keeper's copies of a workspace vault's key, for whoever was waiting")
@gate("runner", setting=True)  # the box's runner token, or its owner
def post_vault_keeper_workspace_wraps(request: HttpRequest, runner_id: uuid.UUID, vault_id: uuid.UUID,
                                      payload: ZkWrapsIn) -> VaultKeeperGrantOut:
    """As for an agent: refused unless this box holds the vault's current key, and
    for any target that is not waiting."""

    runner = runner_or_404(request, runner_id)
    try:
        n = vault_keeper.grant_workspace(runner, vault_id, kv=payload.kv, wraps=payload.wraps)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return VaultKeeperGrantOut(granted=n)


def _rotate(request, runner_id, vault, payload: VaultKeeperRotateIn) -> VaultKeeperGrantOut:
    runner = runner_or_404(request, runner_id)
    if vault is None:
        raise zk_problem(zk.ZkError(404, "no_such_vault", "no such vault"))
    try:
        vault_keeper.rotate(runner, vault, new_kv=payload.new_kv, wraps=payload.wraps, values=payload.values,
                            pins=payload.pins)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return VaultKeeperGrantOut(granted=len(payload.wraps))


@router.post("/runners/{runner_id}/vault-keeper/{slug}/rotate", response=VaultKeeperGrantOut,
             summary="A keeper gives an agent's vault a fresh key after a fleet's approval ended")
@gate("runner", setting=True,
      step_up="runner protocol: a box's own token; the values are ciphertext under a key only holders open")
def post_vault_keeper_rotate(request: HttpRequest, runner_id: uuid.UUID, slug: str,
                             payload: VaultKeeperRotateIn) -> VaultKeeperGrantOut:
    """`{new_kv, wraps, values, pins}`. Refused (403 `zk_not_a_holder`) unless this box
    holds the agent's current key, and (409 `zk_no_rotation_due`) unless the vault is
    marked for rotation. `granted` is how many copies of the new key were stored."""

    agent = Agent.objects.filter(slug=slug).first()
    return _rotate(request, runner_id, vault_members.vault_for_agent(agent) if agent else None, payload)


@router.post("/runners/{runner_id}/vault-keeper/vaults/{vault_id}/rotate", response=VaultKeeperGrantOut,
             summary="A keeper gives a workspace vault a fresh key after a fleet's approval ended")
@gate("runner", setting=True,
      step_up="runner protocol: a box's own token; the values are ciphertext under a key only holders open")
def post_vault_keeper_workspace_rotate(request: HttpRequest, runner_id: uuid.UUID, vault_id: uuid.UUID,
                                       payload: VaultKeeperRotateIn) -> VaultKeeperGrantOut:
    """As for an agent's vault."""

    return _rotate(request, runner_id, Vault.objects.filter(pk=vault_id, kind=Vault.WORKSPACE).first(), payload)


def _put_pins(request, runner_id, vault, payload: VaultKeeperPinsIn) -> VaultKeeperPinsOut:
    runner = runner_or_404(request, runner_id)
    if vault is None:
        raise zk_problem(zk.ZkError(404, "no_such_vault", "no such vault"))
    try:
        out = vault_keeper.put_pins(runner, vault, kv=payload.kv, expected_version=payload.expected_version,
                                    value=payload.value, client=request.headers.get("X-Canopy-Client", ""))
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return VaultKeeperPinsOut(**out)


@router.put("/runners/{runner_id}/vault-keeper/{slug}/pins", response=VaultKeeperPinsOut,
            summary="A keeper's shared record of whose key it trusted, for an agent's vault")
@gate("runner", setting=True)  # the box's runner token, or its owner
def put_vault_keeper_pins(request: HttpRequest, runner_id: uuid.UUID, slug: str,
                          payload: VaultKeeperPinsIn) -> VaultKeeperPinsOut:
    """`{kv, expected_version, value}`: the record, encrypted under the vault key
    (canopy-web cannot read it). Only a box holding the current key may write it,
    over the version it read (409 `keeper_pins_stale`: read again and merge)."""

    agent = Agent.objects.filter(slug=slug).first()
    return _put_pins(request, runner_id, vault_members.vault_for_agent(agent) if agent else None, payload)


@router.put("/runners/{runner_id}/vault-keeper/vaults/{vault_id}/pins", response=VaultKeeperPinsOut,
            summary="A keeper's shared record of whose key it trusted, for a workspace vault")
@gate("runner", setting=True)  # the box's runner token, or its owner
def put_vault_keeper_workspace_pins(request: HttpRequest, runner_id: uuid.UUID, vault_id: uuid.UUID,
                                    payload: VaultKeeperPinsIn) -> VaultKeeperPinsOut:
    """As for an agent's vault."""

    return _put_pins(request, runner_id, Vault.objects.filter(pk=vault_id, kind=Vault.WORKSPACE).first(),
                     payload)


@router.post("/runners/{runner_id}/delegated-checks", response=RunnerDelegatedCheckOut,
             summary="A machine reports what it found probing a credential delegated to an agent")
# a box that runs the agent, reporting on a credential sealed to it
@gate("runner", "runner-holds-agent", kind="runner-protocol", step_up="runner protocol")
def post_delegated_checks(request: HttpRequest, runner_id: uuid.UUID,
                          payload: RunnerDelegatedCheckIn) -> RunnerDelegatedCheckOut:
    """canopy-web cannot open a credential a person delegated to an agent, so the machines
    that run the agent probe it (for GitHub: may it push to, and open a pull request on,
    the agent's repo) and report here. Recorded on the entry as checked by this machine;
    a failed probe is what tells its person to replace it. Only from a box that runs the
    agent; nothing it reports changes who the entry is sealed to or whose it is."""

    runner = runner_or_404(request, runner_id)
    agent = Agent.objects.filter(slug=payload.agent).first()
    held = accounts.delegated_entries(agent).filter(name=payload.name).first() if agent else None
    if held is None or not any(k.runner_id == runner.pk for k in accounts.entry_devices(held, agent)):
        raise zk_problem(zk.ZkError(404, "not_found", "no such delegated credential"))
    entry = delegations.record_checks(agent, payload.name, checks=[c.model_dump() for c in payload.checks],
                                      provider_expires_at=payload.provider_expires_at,
                                      error=payload.error, by=runner.name)
    if entry is None:
        raise zk_problem(zk.ZkError(404, "not_found", "no such delegated credential"))
    return RunnerDelegatedCheckOut(label=accounts.label(entry, agent))


@router.post("/runners/{runner_id}/vault-keeper/rotation-entries/{entry_id}/report", response={204: None},
             summary="A keeper says it could not do a rotation campaign's rotation it was handed")
@gate("runner", kind="runner-protocol")  # the box's runner token, or its owner
def post_vault_keeper_rotation_report(request: HttpRequest, runner_id: uuid.UUID, entry_id: uuid.UUID,
                                      payload: VaultKeeperRotationReportIn):
    """`{ok, detail}`. `ok: false` marks the campaign's entry `failed` with `detail` (it is
    offered again on the next pass, to this box or another holder). Only for an entry this
    box was handed in its keeper work (403 `zk_not_a_holder`)."""

    runner = runner_or_404(request, runner_id)
    try:
        vault_keeper.report_rotation(runner, entry_id, ok=payload.ok, detail=payload.detail)
    except zk.ZkError as exc:
        raise zk_problem(exc) from exc
    return 204, None
