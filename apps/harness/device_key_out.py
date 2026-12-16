"""What a device key shows: its row, and the agents it opens or is waiting on (the non-route half of api_device_keys.py, so `apps/agents` need not import a route module).
"""
from __future__ import annotations

from apps.agents.models import Agent
from apps.passkeys.models import UserVaultKeyset

from . import device_keys, machine_names
from .models import Runner, RunnerDeviceKey
from .schemas import (
    DeviceKeyAgentOut,
    DeviceKeyVouchOut,
    RunnerDeviceKeyFleetOut,
    RunnerDeviceKeyOut,
)


def fleet_of(runner: Runner, seen: dict | None = None) -> RunnerDeviceKeyFleetOut | None:
    """The fleet a member runner belongs to, with how many machines it has now and how
    many of them stand by; None for a runner that is no fleet's. `seen`: one read per
    fleet for a list of many keys."""
    if not runner.fleet_id:
        return None
    # Per tree: each organisation a fleet serves names it its own way (`machine_names.fleet_name`).
    seen_key = (runner.fleet_id, runner.fleet_tree_id)
    if seen is not None and seen_key in seen:
        return seen[seen_key]
    powers: dict[str, set] = {}
    for iid, power in (Runner.objects.filter(fleet_id=runner.fleet_id).exclude(status=Runner.RETIRED)
                       .values_list("instance_id", "power")):
        powers.setdefault(iid, set()).add(power)
    fleet = runner.fleet
    out = RunnerDeviceKeyFleetOut(
        id=fleet.pk, name=machine_names.fleet_name(runner), workspace=fleet.workspace_id, machines=len(powers),
        standby=sum(1 for p in powers.values() if not p & {Runner.POWER_ON, Runner.POWER_WAKING, Runner.POWER_HELD}))
    if seen is not None:
        seen[seen_key] = out
    return out


def key_out(key: RunnerDeviceKey, *, can_manage: bool, fleets_seen: dict | None = None) -> RunnerDeviceKeyOut:
    return RunnerDeviceKeyOut(
        id=key.pk, runner=key.runner_id, runner_name=key.runner.name,
        runner_host=key.runner.host, runner_kind=key.runner.kind, jkt=key.jkt,
        kind=key.kind, label=key.label, role_arn=key.role_arn, status=key.status,
        ecdh_jkt=key.ecdh_jkt, ecdh_public_jwk=key.ecdh_public_jwk or {}, ecdh_store=key.ecdh_store,
        reapproval=key.status == RunnerDeviceKey.PENDING and key.approved_at is not None,
        ecdh_waiting=key.ecdh_waiting,
        rsa_kid=key.rsa_kid, rsa_public_jwk=key.rsa_public_jwk or {}, rsa_store=key.rsa_store,
        rsa_waiting=key.rsa_waiting,
        created_at=key.created_at,
        approved_at=key.approved_at,
        approved_by_email=(key.approved_by.email if key.approved_by_id else ""),
        revoked_at=key.revoked_at, last_used_at=key.last_used_at, can_manage=can_manage,
        fleet=fleet_of(key.runner, fleets_seen),
    )


def zk_agents_waiting_on(user, key: RunnerDeviceKey, *, assume_active: bool = False, agents=None, facts=None) -> list[str]:
    """Zero-knowledge agents `user` administers that this (now active) key
    should be granted the vault key of — the "Grant" offer after approving.
    `assume_active`: as if it were approved (the list, for a pending key).

    An agent born zero-knowledge (kv 0) has no vault key to grant, only values
    sealed to whoever could read it when each was saved. It is listed when one
    of those values was not sealed to this key: the browser then creates the
    agent's vault key in the same passkey touch (opening the sealed values with
    the person's own key), so a machine approved later can read them too —
    nobody has to "finish setting up" an agent by hand."""
    if not key.ecdh_jkt or key.status == RunnerDeviceKey.REVOKED or not (assume_active or key.ecdh_ready):
        return []
    from apps.agents.credentials import zk

    if agents is None:
        agents = Agent.objects.select_related("workspace", "owner")
    return sorted(
        agent.slug for agent in agents
        if agent.is_admin(user) and device_keys.runner_serves_agent(key.runner, agent, facts)
        and zk.device_waits(agent, key)
    )


def zk_agents_to_vouch_for(user, key: RunnerDeviceKey, *, assume_active: bool = False, agents=None,
                           facts=None) -> list[DeviceKeyVouchOut]:
    """Zero-knowledge agents whose vault `user` is a member of WITHOUT managing it, that
    this key — `user`'s own machine — waits on a copy of the vault key for; and the agents
    a zero-knowledge WORKSPACE vault waiting on it accepts their signature under
    (`workspace_vouch`).

    Their approval signs the machine, and when they hold their own copy of the vault key
    (`my_wrap`) their browser hands the key to the machine itself
    (`zk.add_own_device_wraps`); otherwise a keeper wraps to the signed machine, with
    nobody else asked.
    Without this, a member who approved their own box would be told nothing and the
    agent's owner would get a "no vault-key wrap" alert. The agents `zk_agents_waiting_on` lists are left out: their
    manager grants directly."""
    if not key.ecdh_jkt or key.status == RunnerDeviceKey.REVOKED or not (assume_active or key.ecdh_ready):
        return []
    from apps.agents.credentials import vault_members, workspace_vouch, zk  # noqa: PLC0415 — cycle via apps.agents.credentials

    # Whose machine it is: the runner's owner, else whoever approves it — the caller,
    # for a key they are about to approve.
    person = key.runner.owner_id or key.approved_by_id or (user.pk if assume_active else None)
    if person != user.pk or not UserVaultKeyset.objects.filter(user=user).exists():
        return []
    out = []
    if agents is None:
        agents = Agent.objects.select_related("workspace", "owner")
    for agent in (a for a in agents if a.zk_kv > 0):
        vault = vault_members.vault_for_agent(agent)
        role = vault_members.role_of(vault, user)
        if role is None or (agent.is_admin(user) and vault_members.is_admin(role)):
            continue
        if device_keys.runner_serves_agent(key.runner, agent, facts) and zk.device_waits(agent, key):
            mine = zk.my_wrap(agent, user)
            out.append(DeviceKeyVouchOut(slug=agent.slug, agent_id=str(agent.pk), kv=agent.zk_kv,
                                         my_wrap=mine.wrap if mine is not None else None))
    # And for each zero-knowledge workspace vault waiting on the machine: the agents it
    # serves that the person signs under, whatever their kv and whoever administers them
    # (DIM-SA-W175 ran only a kv-0 agent its person owns, so nothing above named it).
    have = {a.slug for a in out}
    out += [DeviceKeyVouchOut(slug=a.slug, agent_id=str(a.pk))
            for a in workspace_vouch.agents_to_sign_under(user.pk, key, facts) if a.slug not in have]
    return sorted(out, key=lambda a: a.slug)


def agents_key_opens(key: RunnerDeviceKey, agents: list, facts=None) -> list[DeviceKeyAgentOut]:
    """Of `agents`, the ones this key can open right now: its decryption key is
    approved, the box serves the agent, and nothing of the agent's is still
    waiting on it (`zk.device_waits`) — "can open Hal, Eva" on Settings."""
    if not key.ecdh_ready:
        return []
    from apps.agents.credentials import zk

    return [DeviceKeyAgentOut(slug=a.slug, name=a.display_name) for a in agents
            if device_keys.runner_serves_agent(key.runner, a, facts) and not zk.device_waits(a, key)]
