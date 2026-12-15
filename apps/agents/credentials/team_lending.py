"""Accounts lent to a TEAM: one sign-in, used by every agent in the team.

A person lends an agent their own account (or an agent's they own) with
`accounts`: one entry per agent. A team (`apps/workspaces/teams.py`) is a few people and
agents working together, so lending to each agent in turn is the wrong grain: someone
added later would have nothing, and withdrawing means finding every copy. A credential
lent to the team (`models.TeamCredential`) is stored once and served to each agent that
is in the team at the moment it asks.

THE RULES, the same as an agent's delegated entry except where the team is the unit:

- Who lends: an owner or admin of the team (`may_lend`), with an account of their own or
  the Google account of an agent they own (`google_mint.lending_agent`).
- Sealed to (`devices`): every machine that would hold a delegated entry of theirs for
  ANY agent in the team (`accounts.delegated_devices`: cloud runners that run it, and
  runners of their own), and their own vault key. Never under a vault key, never to
  canopy-web, never to another person's laptop.
- Bound to the team, not an agent (`binding_id`): the AAD and HKDF info name
  "team:<slug>", so a copy cannot be replayed as one agent's entry, nor one team's as
  another's.
- In force (`serves`): while its person is still an owner or admin of the team, its
  lending agent (if any) is still theirs, and, for an agent, while that agent is in
  the team. Leaving the team stops it at once; no copy needs deleting.
- An agent's own delegated entry of the same name comes first (`accounts.resolve_payload`).
- A machine that holds it re-seals it to waiting machines (`keeper_work`, `reseal`),
  as for an agent's entry, judging each machine by the endorsements of an agent of the
  team that the machine runs.
"""
from __future__ import annotations

from django.db import transaction

from apps.harness import device_keys
from apps.harness.models import RunnerDeviceKey
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from ..models import Agent, TeamCredential
from . import accounts, vault_engine, zk_endorse, zk_seal
from .zk import ZkError


def binding_id(team) -> str:
    """What a team credential's ciphertext is bound to, in the place an agent's id takes."""
    return f"team:{getattr(team, 'pk', team)}"


def is_team(workspace) -> bool:
    return bool(workspace is not None and workspace.is_team)


def team_agents(team) -> list:
    return list(Agent.objects.filter(workspace=team).order_by("slug"))


def may_lend(team, person) -> bool:
    """An owner or admin of the team: lending to it is deciding what its agents can reach."""
    return (is_team(team) and person is not None
            and perms.role_allows(wsvc.member_role(person, team), perms.MEMBERS_MANAGE))


def entries(team):
    return TeamCredential.objects.filter(team=team).select_related("delegated_by", "delegated_by_agent", "team")


def entries_for(agent):
    """The credentials lent to the team `agent` is in (none outside a team)."""
    if not agent.workspace_id:
        return TeamCredential.objects.none()
    return entries(agent.workspace_id).filter(team__kind="team")


# ---- the machines ---------------------------------------------------------------------

def devices(team, person, agents=None, facts=None) -> list:
    """Every machine a credential `person` lent to `team` may be sealed to: those that would
    hold a delegated entry of theirs for any agent in the team, once each."""
    agents = team_agents(team) if agents is None else agents
    if facts is None and agents:
        facts = device_keys.serving_facts(agents)
    seen: dict = {}
    for agent in agents:
        for k in accounts.delegated_devices(agent, person, facts):
            seen.setdefault(k.pk, k)
    return list(seen.values())


def recipients(team, person) -> list[tuple[str, str, dict]]:
    """What a runner seals a team sign-in to (P-256 keys), as `accounts.recipients`."""
    out = [("device", k.ecdh_jkt, k.ecdh_public_jwk) for k in devices(team, person)]
    ks = accounts._keyset(person)
    if ks is not None:
        out.append(("member", str(ks.user_id), ks.public_jwk))
    return out


def check_write(team, name: str, value: str, devs, person) -> str:
    value = zk_seal.check_sealed_value(value, name)
    ks = accounts._keyset(person)
    vault_engine.refuse_downgraded_seal(name, value, devs, [ks] if ks is not None else [])
    return value


# ---- in force ---------------------------------------------------------------------------

def serves(entry, agent=None) -> bool:
    """May a resolve hand `entry` out now (to `agent`, when given)."""
    if accounts.session_ended(entry):
        return False
    team = entry.team
    if not is_team(team):
        return False
    if agent is not None and agent.workspace_id != entry.team_id:
        return False
    person = entry.delegated_by
    if not may_lend(team, person):
        return False
    return not (entry.delegated_by_agent_id and entry.delegated_by_agent.owner_id != person.pk)


def waiting_machines(entry, devs=None) -> list:
    devs = devices(entry.team, entry.delegated_by) if devs is None else devs
    return [k for k in devs if not accounts.holds(entry.value_zk, k)]


def label(entry) -> str:
    provider = accounts.PROVIDER_NAMES.get(entry.provider) or entry.provider or "Credential"
    account = (entry.identity or {}).get("email", "")
    who = entry.delegated_by.get_full_name() or entry.delegated_by.email if entry.delegated_by_id else "?"
    out = f"{provider} · {account} · lent to the team by {who}" if account else f"{provider} · lent by {who}"
    if any(not c.get("ok", True) for c in entry.checks or []):
        return out + " · no longer works — lend it again"
    return out


def describe(entry) -> dict:
    """Never a secret: what the team page shows of one lent credential."""
    devs = devices(entry.team, entry.delegated_by)
    return {
        "id": entry.pk,
        "name": entry.name,
        "label": label(entry),
        "provider": entry.provider,
        "account": str((entry.identity or {}).get("email") or ""),
        "services": [s for s in (entry.identity or {}).get("services") or []],
        "lent_by_email": entry.delegated_by.email if entry.delegated_by_id else "",
        "lent_by_name": (entry.delegated_by.get_full_name() or "") if entry.delegated_by_id else "",
        "purpose": entry.purpose,
        "machines": accounts.machines_that_can_open(entry),
        "waiting": sorted({k.runner.name for k in waiting_machines(entry, devs)}),
        "in_force": serves(entry),
        "created_at": entry.created_at,
        "updated_at": entry.updated_at,
    }


# ---- a runner's resolve -------------------------------------------------------------------

def resolve_payload(agent, device_key, taken=()) -> dict:
    """Beside `accounts.resolve_payload`: each credential lent to `agent`'s team, in force,
    sealed to `device_key`, which must be a machine that may hold one for `agent` itself.
    Names in `taken` (the agent's own delegated entries) are left out: those come first."""
    if device_key is None or not device_key.ecdh_jkt:
        return {}
    out = {}
    for entry in entries_for(agent):
        if entry.name in taken or not serves(entry, agent) or not accounts.holds(entry.value_zk, device_key):
            continue
        if device_key.pk not in {k.pk for k in accounts.delegated_devices(agent, entry.delegated_by)}:
            continue
        out[entry.name] = {
            "value_zk": entry.value_zk,
            "binding_id": binding_id(entry.team_id),
            "provider": entry.provider,
            "identity": entry.identity or {},
            "delegated_by_email": entry.delegated_by.email if entry.delegated_by_id else "",
            "team": entry.team_id,
            "waiting": [{"kind": "device", "target": k.ecdh_jkt, "public_jwk": k.ecdh_public_jwk,
                         "runner_name": k.runner.name} for k in waiting_machines(entry)],
        }
    return out


def withheld_payload(agent, taken=()) -> list[dict]:
    from . import authority  # noqa: PLC0415 — authority imports accounts' neighbours

    return [{"name": e.name, "provider": e.provider, "label": label(e),
             "delegated_by_email": e.delegated_by.email if e.delegated_by_id else "",
             "use": f"{e.provider or e.name}: {authority.stance(authority.DIRECT, authority.DELEGATED).why}"}
            for e in entries_for(agent) if e.name not in taken and serves(e, agent)]


# ---- keeping it: a machine that holds it re-seals for one that waits ----------------------

def _held_by(runner, mine) -> list:
    if not mine:
        return []
    return [e for e in TeamCredential.objects.filter(team__kind="team").select_related(
                "team", "delegated_by", "delegated_by_agent")
            if mine & zk_seal.sealed_targets(e.value_zk)]


def keeper_work(runner, mine=None) -> list[dict]:
    """For each team credential this box holds that a machine waits for: the same work an
    agent's entry gives (`accounts.keeper_work`), for ONE agent of the team at a time,
    whose endorsements and signed record the box judges that agent's waiting machines by.
    The next poll takes the next agent: one write per credential per poll, never two
    keepers' re-seals racing on one value."""
    out = []
    for entry in _held_by(runner, accounts.box_targets(runner) if mine is None else mine):
        if not serves(entry):
            continue
        agents = team_agents(entry.team)
        facts = device_keys.serving_facts(agents) if agents else None
        devs = devices(entry.team, entry.delegated_by, agents, facts)
        holder = next((k for k in devs if k.runner_id == runner.pk and accounts.holds(entry.value_zk, k)), None)
        if holder is None:
            continue
        waiting = {k.pk for k in waiting_machines(entry, devs)}
        if not waiting:
            continue
        for agent in agents:
            theirs = [k for k in accounts.delegated_devices(agent, entry.delegated_by, facts) if k.pk in waiting]
            if not theirs:
                continue
            out.append({
                "agent": agent.slug, "agent_id": str(agent.pk), "binding_id": binding_id(entry.team_id),
                "name": entry.name, "device_jkt": holder.ecdh_jkt, "value_zk": entry.value_zk,
                "expect": vault_engine.value_digest(entry.value_zk),
                "recipients": accounts._recipient_rows(entry, agent, devs),
                "waiting": [k.ecdh_jkt for k in theirs],
                "endorsements": [{**e, "agent_id": str(agent.pk)} for e in zk_endorse.endorsements(agent, facts)],
                "reseal_path": f"/api/harness/runners/{runner.pk}/vault-keeper/{agent.slug}/delegated/{entry.name}",
                "_holder": holder, "_agent": agent,
            })
            break
    if out:
        records = {}
        for w in out:
            agent = w.pop("_agent")
            records.update(accounts._vault_records(runner, {w["agent_id"]: w.pop("_holder")}, [agent]))
        for w in out:
            w["record"] = records.get((w["agent_id"], w["device_jkt"]))
    return out


def entry_for_reseal(agent, name: str):
    """The team credential a keeper names by one of the team's agents (`reseal_path`)."""
    return entries_for(agent).filter(name=name).first()


def reseal(entry, *, value_zk: str, expect: str, runner) -> list[str]:
    """`accounts.reseal` for a team credential: every recipient a machine that may hold it
    (for any agent of the team) or its person; every machine that holds it now kept; the
    writer must have held it and still does; `expect` checked under the team row's lock."""
    value_zk = zk_seal.check_sealed_value(value_zk, entry.name)
    with transaction.atomic():
        entry = TeamCredential.objects.select_for_update(of=("self",)).select_related(
            "team", "delegated_by", "delegated_by_agent").get(pk=entry.pk)
        if not serves(entry):
            raise ZkError(404, "not_found", f"no credential {entry.name} is lent to this team")
        if vault_engine.value_digest(entry.value_zk) != (expect or "").strip().lower():
            raise ZkError(409, "zk_value_changed", f"{entry.name} changed since you read it")
        eligible = devices(entry.team, entry.delegated_by)
        allowed = accounts.allowed_targets(eligible, entry.delegated_by_id)
        old, given = zk_seal.sealed_targets(entry.value_zk), zk_seal.sealed_targets(value_zk)
        mine = [k for k in eligible if k.runner_id == runner.pk]
        if not any(accounts.holds(entry.value_zk, k) for k in mine) or not any(
                accounts.holds(value_zk, k) for k in mine):
            raise ZkError(403, "zk_not_a_holder", f"this runner holds no copy of the team's {entry.name}")
        stray = sorted(t for _, t in given - allowed)
        if stray:
            raise ZkError(422, "zk_invalid_target",
                          f"{entry.name} may be sealed only to the machines that run the team's agents: "
                          f"{', '.join(stray)}")
        person = {t for t in old & allowed if t[0] == "member"}
        if (any(accounts.holds(entry.value_zk, k) and not accounts.holds(value_zk, k) for k in eligible)
                or not person <= given):
            raise ZkError(422, "zk_rewrap_required", f"{entry.name} must stay sealed to every machine that holds it")
        check_write(entry.team, entry.name, value_zk, eligible, entry.delegated_by)
        entry.value_zk = value_zk
        entry.save(update_fields=["value_zk", "updated_at"])
    return accounts.machines_that_can_open(entry)


def prune(entry) -> list[str]:
    """Drop every recipient that may no longer hold it (`accounts.prune`, for the team)."""
    allowed = accounts.allowed_targets(devices(entry.team, entry.delegated_by), entry.delegated_by_id)
    kept, dropped = zk_seal.keep_only(entry.value_zk, allowed)
    if not dropped:
        return []
    with transaction.atomic():
        fresh = TeamCredential.objects.select_for_update().get(pk=entry.pk)
        if fresh.value_zk != entry.value_zk:
            return prune(fresh)
        fresh.value_zk = kept
        fresh.save(update_fields=["value_zk", "updated_at"])
    jkts = [t for kind, t in dropped if kind == "device"]
    names = dict(RunnerDeviceKey.objects.filter(ecdh_jkt__in=jkts).values_list("ecdh_jkt", "runner__name"))
    names.update(RunnerDeviceKey.objects.filter(rsa_kid__in=jkts).values_list("rsa_kid", "runner__name"))
    return sorted({names.get(t, t) for t in jkts} | {f"person {t}" for kind, t in dropped if kind == "member"})


def may_withdraw(entry, user) -> bool:
    """Its person, or an owner or admin of the team."""
    return user is not None and (entry.delegated_by_id == user.pk or may_lend(entry.team, user))
