"""Which agents a runner fleet runs, and whether its machines can open each one's
zero-knowledge secrets: the fleet page's Agents section
(`GET /api/harness/runner-fleets/{id}/agents`).

An agent is listed when its work can reach a runner of the fleet: the same answer the
claim gives (`routing.agents_routed_to_of`: the agent's runner list, a runner rule, or the
workspace runner order). Its secrets stay sealed until a person who manages its vault
approves it ONCE for the fleet: their browser wraps the vault key to one member's key
(the ordinary grant, `zk.add_wraps`), and because every member of a tree holds the tree's
one ECDH key, canopy-web copies that ciphertext to every other member at once and keeps
the tree's own copy for the machines that join later (`fleets.share_device_wraps`,
`fleets.refresh_wraps`). Nothing here grants anything.

Only the caller's own trees are read: the fleet's own (the page is its owner's) and any
other tree they approved. Another organisation's agents on the same machines are theirs.
"""
from __future__ import annotations

from .fleets import _holders, _key_jkt, _members_of
from .models import Runner, RunnerDeviceKey
from .routing import ServingFacts
from .routing_serving import agents_routed_to_of

READY, WAITING, NEEDS_PERSON = "ready", "waiting", "needs_person"
#: The agent's vault has no key yet (kv 0) and some secret is not sealed to the fleet.
NO_KEY = "no_key"


def agents_of(fleet, user) -> list[dict]:
    """One row per agent routed to the caller's runners on this fleet (`RunnerFleetAgentOut`)."""
    from apps.passkeys.models import UserVaultKeyset  # noqa: PLC0415 — passkeys imports harness

    has_keyset = UserVaultKeyset.objects.filter(user=user).exists()
    out: list[dict] = []
    for holder in _holders(fleet):
        if holder.owner_id != user.pk or holder.status != "active":
            continue
        jkt = _key_jkt(holder.ecdh_public_jwk)
        members = list(_members_of(holder).exclude(status=Runner.RETIRED)
                       .select_related("owner").prefetch_related("declared_flags", "enrollments"))
        if not jkt or not members:
            continue
        routed = agents_routed_to_of(members)
        agents = sorted({a.pk: a for rs in routed.values() for a in rs}.values(), key=lambda a: a.slug)
        if not agents:
            continue
        facts = ServingFacts(members, agents)
        keys = list(RunnerDeviceKey.objects.filter(runner__in=members, status=RunnerDeviceKey.ACTIVE, ecdh_jkt=jkt)
                    .select_related("runner"))
        for agent in agents:
            out.append(_row(agent, holder, jkt, keys, facts, user, has_keyset))
    return out


def _row(agent, holder, jkt: str, keys: list, facts, user, has_keyset: bool) -> dict:
    from apps.agents.credentials import vault_members, zk  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import AgentCredential, AgentVaultWrap  # noqa: PLC0415 — as above

    row = {"slug": agent.slug, "name": agent.display_name, "workspace": agent.workspace_id,
           "tree": holder.workspace_id, "status": READY, "can_give": False, "key": None, "detail": "",
           "granters": []}
    kv = agent.zk_kv
    vault = vault_members.vault_for_agent(agent)
    if kv:
        copy = (holder.vault_wraps or {}).get(str(vault.pk), {}) if vault is not None else {}
        if copy.get("kv") == kv or AgentVaultWrap.objects.filter(
                agent=agent, kv=kv, kind=AgentVaultWrap.DEVICE, device_key__in=keys).exists():
            return row
    eligible = [k for k in zk.eligible_device_keys(agent, facts) if k.ecdh_jkt == jkt]
    if not eligible:
        stored = AgentCredential.objects.filter(agent=agent).exclude(value_zk="").exclude(account="delegated")
        if kv == 0 and not stored.exists():
            row["detail"] = "No secrets are stored yet."
            return row
        row["status"] = NEEDS_PERSON
        row["detail"] = _why_none(agent, holder, keys)
        return row
    waiting = zk.devices_waiting(agent, eligible)
    if not waiting:
        return row
    # Aim at ONE machine, one in service if there is one: the copy reaches the others.
    key = sorted((k for k in eligible if k.pk in waiting),
                 key=lambda k: (k.runner.power != Runner.POWER_ON, k.runner.name))[0]
    row["key"] = key.pk
    ms = vault_members.members(vault)
    manages = vault_members.is_admin(vault_members.role_of(vault, user)) and agent.is_admin(user)
    if not kv:
        return _no_key_yet(row, agent, ms, user, manages, has_keyset)
    held, _ = zk.copies(agent)
    row["granters"] = [e for e in vault_members.granters(ms, held) if e]
    has_copy = zk.my_wrap(agent, user) is not None
    row["can_give"] = bool(manages and has_keyset and has_copy)
    if zk.wrap_route(agent, key) == "keeper":
        row["status"] = WAITING
        row["detail"] = (("The fleet is approved for this organisation's vaults; a keeper passes it the key "
                          "within minutes." if zk.chartered(agent, key) else
                          "A person confirmed this fleet; a keeper passes it the key within minutes.")
                         + " Nothing to do unless it is still waiting in an hour.")
        return row
    if row["can_give"]:
        row["status"] = WAITING
        row["detail"] = "One approval covers every machine of the fleet, now and after replacements."
        return row
    row["status"] = NEEDS_PERSON
    who = ", ".join(row["granters"][:3]) or f"someone who manages {agent.slug}'s vault"
    if not manages:
        why = f"You do not manage {agent.slug}'s vault"
    elif not has_keyset:
        why = "You have no vault key yet (Settings → Security)"
    else:
        why = f"You hold no copy of {agent.slug}'s vault key"
    row["detail"] = (f"{why}. A person who holds it ({who}) opens this page and gives the fleet access, "
                     "with one passkey touch.")
    return row


def _no_key_yet(row: dict, agent, ms: dict, user, manages: bool, has_keyset: bool) -> dict:
    """The agent's vault has no key yet (kv 0): each secret is sealed straight to the people
    and machines that could read it when it was saved, and this fleet's machines were not
    among them. No keeper can pass on a key that does not exist, so nothing happens by
    itself. Giving access here first MAKES the key in the browser, opening every stored
    secret with the giver's own key: only someone every secret was sealed to can do it
    (anyone else's attempt fails before anything is written). Who that is comes from the
    sealed entries' recipients, which are public."""
    from apps.agents.credentials import vault_members  # noqa: PLC0415 — agents imports harness

    openers = _opens_every_secret(agent)
    makers = [e for e in vault_members.granters(ms, openers) if e]
    row["granters"] = makers
    row["status"] = NO_KEY
    row["can_give"] = bool(manages and has_keyset and user.pk in openers)
    if row["can_give"]:
        row["detail"] = (f"No one has set up {agent.slug}'s vault key yet, so no keeper can pass it on. "
                         "Giving access sets it up from your copy of its secrets; the fleet then has it on "
                         "every machine.")
        return row
    owner = getattr(agent.owner, "email", "") or "its owner"
    if makers:
        who = ", ".join(makers[:3])
        row["detail"] = (f"No one has set up {agent.slug}'s vault key yet, so no keeper can pass it on. "
                         f"Only someone its secrets were saved for can set it up: {who} opens this page "
                         "and gives the fleet access (or uses Give access on the agent's vault page). "
                         "After that the fleet gets it automatically.")
    else:
        row["detail"] = (f"No one has set up {agent.slug}'s vault key yet, and no one who manages its vault "
                         f"can open every one of its secrets. {owner} saves its secrets again on the agent's "
                         "vault page, which seals them to this fleet's machines too.")
    return row


def may_make_first_key(agent, user) -> bool:
    """May `user`'s browser make `agent`'s first vault key now, with no one else's copy: it has none
    (kv 0) and some stored secret, `user` manages its vault, has a vault key with a recovery code (the
    new key's way back, so no code is shown mid-touch) and every stored secret is sealed to them
    (`_opens_every_secret`). What a connection share's passkey touch does on the side
    (`apps/connections/sharing.py::vault_setup`), so a fleet charter reaches the agent's secrets."""
    from apps.agents.credentials import vault_members, zk  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import AgentCredential  # noqa: PLC0415 — as above

    if agent.zk_kv or not user.is_active:
        return False
    if not AgentCredential.objects.filter(agent=agent).exclude(value_zk="").exclude(account="delegated").exists():
        return False
    vault = vault_members.vault_for_agent(agent)
    if vault is None or not vault_members.is_admin(vault_members.role_of(vault, user)) or not agent.is_admin(user):
        return False
    return zk.has_recovery_seal(user.pk) and user.pk in _opens_every_secret(agent)


def _opens_every_secret(agent) -> set[int]:
    """The people every stored (non-delegated) secret of a kv-0 agent is sealed to: who can
    open all of them to make the vault key. Empty when one is not sealed at all."""
    from apps.agents.credentials.zk_seal import is_sealed, sealed_targets  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import AgentCredential  # noqa: PLC0415 — as above

    people: set[int] | None = None
    for value in (AgentCredential.objects.filter(agent=agent).exclude(account="delegated")
                  .values_list("value_zk", flat=True)):
        if not is_sealed(value):
            return set()
        mine = {int(t) for kind, t in sealed_targets(value) if kind == "member" and str(t).isdecimal()}
        people = mine if people is None else people & mine
        if not people:
            return set()
    return people or set()


def _why_none(agent, holder, keys: list) -> str:
    """Why no machine of the tree may hold the agent's key at all."""
    from apps.agents.credentials import zk  # noqa: PLC0415 — agents imports harness

    if not keys or all(k.ecdh_approved_at is None for k in keys):
        return "The fleet's machines have no approved key to open secrets with yet."
    owner = getattr(holder.owner, "email", "") or "the fleet's owner"
    if holder.owner_id not in zk.member_ids(agent):
        return (f"Its machines work for {owner}, who is not in {agent.slug}'s vault. A manager of the vault "
                "adds them first; then the fleet can be given access here.")
    return f"None of the fleet's machines may hold {agent.slug}'s key yet."
