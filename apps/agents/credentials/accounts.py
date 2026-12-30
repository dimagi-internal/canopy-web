"""Whose account a vault entry is: the agent's own, or delegated by a person.

THE RULE: an agent acts as itself — with its own credentials or ones a person
delegated to it — or as you only under an act-as-you permission you granted.

Every vault entry carries the same account fields (`models.VaultEntryAccount`). Code
asks this module, never the columns:

- `is_delegated(entry, agent)`: a person's (or another agent's) account, used by
  `agent`. An entry whose `delegated_by_agent` IS `agent` is that agent's own.
- `delegated_devices(agent, person)`: the only machines `person`'s delegated entry is
  sealed to — the cloud boxes that run the agent's turns, and machines of `person`'s
  own that do. Not the vault's members, not its admins, not another admin's laptop,
  not a license holder's box.
- `serves(entry, agent)`: may a resolve hand it out now. Never refuses on a date.
- `label(entry, agent)`: the one sentence every screen and alert uses.

A delegated value is sealed to each of `delegated_devices` (and its person): `zks3`, an
alg per entry (`zk_seal.seal_for_readers`), when one of them has an RSA key and every machine
reads zk-v3, else `zks1` (zk-v1 §6). A machine is named by the key its entry is sealed to —
its ECDH thumbprint or its RSA kid (`zk.device_targets`), so "is it sealed to this machine"
is asked of both (`holds`). Never under the vault key, so no member's browser and not
canopy-web can open it. It is never converted to the vault key either: generic value
writes refuse its name (`refuse_delegated_names`), and it leaves canopy-web only in a
resolve's `delegated` field, to a runner read proved by one of those machines
(`resolve_payload`).

"""
from __future__ import annotations

import datetime as dt

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.common import crypto_policy
from apps.harness import device_keys
from apps.harness.models import Runner, RunnerDeviceKey
from apps.passkeys.models import UserVaultKeyset

from ..models import Agent, AgentCredential, AgentVaultWrap, Vault, VaultEntryAccount
from ..services import runner_may_hold_agent
from . import authority, vault_engine, zk, zk_endorse, zk_seal
from .zk import ZkError

GITHUB_ENTRY = "github-token"
PROVIDER_NAMES = {"github": "GitHub", "google": "Google", "salesforce": "Salesforce", "anthropic": "Claude", "other": ""}


def is_delegated(entry, agent) -> bool:
    if entry.account != VaultEntryAccount.DELEGATED:
        return False
    return not (entry.delegated_by_agent_id and entry.delegated_by_agent_id == agent.pk)


def delegated_entries(agent):
    """The agent vault's delegated entries (its own, by `delegated_by_agent`, excluded)."""
    return (AgentCredential.objects.filter(agent=agent, account=VaultEntryAccount.DELEGATED)
            .exclude(delegated_by_agent=agent).select_related("delegated_by", "delegated_by_agent"))


def delegated_names(agent) -> set[str]:
    return set(delegated_entries(agent).values_list("name", flat=True))


def refuse_delegated_names(agent, names) -> None:
    """A generic value write (a member's browser, the CLI, `PUT /credentials`)
    never touches a delegated entry: it would put a person's credential where the
    vault's members could read it. Only its person replaces it (`delegations.give_github`),
    and only a machine that opened it re-seals it to a new machine (`reseal`)."""
    clash = sorted(delegated_names(agent) & {str(n).strip() for n in names})
    if clash:
        raise ZkError(409, "delegated_entry",
                      f"{', '.join(clash)}: a credential a person delegated to {agent.slug}; only they "
                      "can replace it, and nobody can read it")


# ---- the machines that may open a delegated entry --------------------------------

def delegated_devices(agent, person, facts=None) -> list:
    """The machines a credential `person` delegated to `agent` is sealed to: ACTIVE device
    keys with an APPROVED ECDH key, on a runner that serves `agent` and whose owner is one
    of its admins (`runner_may_hold_agent`), and that is a cloud box or `person`'s own
    (`may_hold_for`). A person's computer without the runner app runs no turn, so it is
    not one."""

    if facts is None:
        keys = (device_keys.keys_for_agent(agent)
                .filter(status=RunnerDeviceKey.ACTIVE, ecdh_approved_at__isnull=False)
                .exclude(ecdh_jkt="").exclude(runner__kind=Runner.COMPUTER)
                .select_related("runner__owner"))
    else:
        # The same keys, read once per agent for every entry (`zk.serving_keys`).
        keys = [k for k in zk.serving_keys(agent, facts) if k.runner.kind != Runner.COMPUTER]
    may_hold = facts.may_hold if facts else runner_may_hold_agent
    return [k for k in keys if may_hold_for(k.runner, person) and may_hold(k.runner, agent)]


def may_hold_for(runner, person, *, own_use: bool = False) -> bool:
    """May `runner` hold a credential `person` delegated? A cloud box, or a machine of
    their own. A laptop's device key sits in its owner's home directory, so its owner
    can open anything sealed to it: another admin's laptop would hand them `person`'s
    token. Being an admin of the agent is trust to run it, not to read its people's
    credentials.

    A `computer` (plain Claude Code, no runner app) runs no turn, so it holds nothing
    for an agent; with `own_use` — the person's own CLI using their own connection —
    their own computer may."""
    if runner.kind == Runner.COMPUTER:
        return own_use and person is not None and runner.owner_id == person.pk
    return runner.kind == Runner.CLOUD or (person is not None and runner.owner_id == person.pk)


def entry_devices(entry, agent, facts=None) -> list:
    """`delegated_devices` for the person `entry` came from."""
    return delegated_devices(agent, entry.delegated_by, facts)


def _keyset(person):
    return UserVaultKeyset.objects.filter(user=person).first() if person is not None else None


def recipients(agent, person) -> list[tuple[str, str, dict]]:
    """Who a delegated value is sealed to: each machine that runs `agent`, and the person
    it came from when they have a vault key (so a browser of theirs could re-seal it).
    P-256 keys: what a `zks1` writer (a runner's CLI) seals to."""

    out = [("device", k.ecdh_jkt, k.ecdh_public_jwk) for k in delegated_devices(agent, person)]
    ks = _keyset(person)
    if ks is not None:
        out.append(("member", str(ks.user_id), ks.public_jwk))
    return out


def holds(value: str, k) -> bool:
    """Is `value` sealed to machine `k`, under either of its names?"""
    return bool(zk.device_targets(k) & zk_seal.sealed_targets(value))


def allowed_targets(devices, person_id) -> set[tuple[str, str]]:
    """Every `(kind, target)` an entry for `devices` or the person may carry."""
    out = set().union(*(zk.device_targets(k) for k in devices))
    if person_id:
        out.add(("member", str(person_id)))
    return out


def check_write(agent, name: str, value: str, devices, person) -> str:
    """The write gates every delegated value passes, whoever sealed it: its shape and the
    policy (`check_sealed_value`), and no downgrade to a reader that has an RSA key
    (`vault_engine.refuse_downgraded_seal`, with `CRYPTO_REFUSE_DOWNGRADE`)."""
    value = zk_seal.check_sealed_value(value, name)
    ks = _keyset(person)
    vault_engine.refuse_downgraded_seal(name, value, devices, [ks] if ks is not None else [])
    return value


def seal(agent, name: str, plaintext: str, person) -> tuple[str, list[str]]:
    """`(sealed value, names of the machines that can open it)`: zks3 with an alg per
    recipient when one has an RSA key and every machine reads zk-v3, else zks1
    (`zk_seal.seal_for_readers`). Refused (409) when no machine that runs `agent` can open
    one yet: a credential nobody can use is a credential nobody notices is missing."""
    devices = delegated_devices(agent, person)
    machines = sorted({k.runner.name for k in devices})
    if not machines:
        raise ZkError(409, "no_machine_can_open",
                      f"no machine that runs {agent.slug} can open a credential of yours yet: a cloud "
                      f"runner that serves {agent.slug}, or a runner of your own, needs an approved "
                      "device key")
    ks = _keyset(person)
    value = zk_seal.seal_for_readers(plaintext, agent_id=str(agent.pk), name=name, kv=agent.zk_kv,
                                     devices=devices, keysets=[ks] if ks is not None else [])
    return check_write(agent, name, value, devices, person), machines


# ---- reading ---------------------------------------------------------------------

def session_until(entry):
    """When a delegated entry lent for a SESSION ends (an aware datetime), else None."""
    raw = (entry.identity or {}).get("session_until") if entry.account == "delegated" else None
    if not raw:
        return None
    try:
        when = dt.datetime.fromisoformat(str(raw))
    except ValueError:
        return dt.datetime.min.replace(tzinfo=dt.timezone.utc)  # unreadable: treat as ended
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def session_ended(entry, now=None) -> bool:
    until = session_until(entry)
    return until is not None and until <= (now or timezone.now())


def drop_ended_sessions(entries) -> list:
    """`entries` without the sessions that have ended, which are deleted: a session
    leaves nothing behind once it is over."""
    keep, ended = [], []
    for e in entries:
        (ended if session_ended(e) else keep).append(e)
    if ended:
        type(ended[0]).objects.filter(pk__in=[e.pk for e in ended]).delete()
    return keep


def _google_mint():
    from . import google_mint  # cycle: google_mint -> accounts  # noqa: PLC0415
    return google_mint


def serves(entry, agent, *, may_delegate: bool | None = None) -> bool:
    """May a resolve hand `entry` out now. Never on a date — except a SESSION, which
    ends when its person said (and at Google, which issued no refresh token). A delegated entry stops the moment its person is no longer an admin of
    the agent (the owner counts; `is_admin` fails closed on someone who left the
    workspace) — or, for an adopted test account the agent manages, the moment it is released or
    lapses (`google_mint.manages_test_account`). One delegated by another agent stops when that
    agent's owner changes. `may_delegate`: `google_mint.may_delegate`'s answer for its person,
    when the caller read that in bulk (`delegations.readiness_many`)."""
    if not is_delegated(entry, agent):
        return True
    if session_ended(entry):
        return False
    person = entry.delegated_by
    if person is None or not (_google_mint().may_delegate(agent, person) if may_delegate is None
                              else may_delegate):
        return False
    if entry.delegated_by_agent_id and entry.delegated_by_agent.owner_id != person.pk:
        return False
    return True


def machines_that_can_open(entry) -> list[str]:
    """Names of the machines a delegated value is sealed to, as stored."""

    names = {t for kind, t in zk_seal.sealed_targets(entry.value_zk) if kind == "device"}
    return sorted(set(RunnerDeviceKey.objects.filter(Q(ecdh_jkt__in=names) | Q(rsa_kid__in=names),
                                                     status=RunnerDeviceKey.ACTIVE)
                      .values_list("runner__name", flat=True)))


def can_come_up(runner) -> bool:
    """Is `runner` up, or one its fleet can start?"""
    return bool(runner.is_reachable or (runner.fleet_id and runner.wakeable))


def held_by_a_running_machine(entry) -> bool:
    """Can a machine that is up, or that its fleet can start, open `entry`? When none can, no
    machine is left to seal it to the ones waiting, and its person gives it again."""
    names = {t for kind, t in zk_seal.sealed_targets(entry.value_zk) if kind == "device"}
    keys = RunnerDeviceKey.objects.filter(Q(ecdh_jkt__in=names) | Q(rsa_kid__in=names),
                                          status=RunnerDeviceKey.ACTIVE).select_related("runner")
    return any(can_come_up(k.runner) for k in keys)


def waiting_machines(entry, agent, facts=None) -> list:
    """Machines that run `agent` and could open `entry`, but it was not sealed to them
    yet: a machine that holds it re-seals it to them (`reseal`). `facts`:
    `device_keys.serving_facts`, when asking of several entries."""
    return [k for k in entry_devices(entry, agent, facts) if not holds(entry.value_zk, k)]


def unsigned_waiting(agent) -> set[str]:
    """The ECDH thumbprints of machines a delegated entry waits for that no current member
    of the vault has signed for. A keeper re-seals only to a signed machine, so these wait
    until a person signs — including one that already holds the vault key, which the
    vault-key offers (`zk.device_waits`) therefore never name: a copy granted from the CLI
    carries no signature."""
    waiting = {k.ecdh_jkt for e in delegated_entries(agent) if serves(e, agent)
               for k in waiting_machines(e, agent)}
    if not waiting:
        return set()
    return waiting - {e["target"] for e in zk_endorse.endorsements(agent) if e["kind"] == "device"}


def resolve_payload(agent, device_key) -> dict:
    """The `delegated` field of a runner's resolve, for the machine `device_key` proved:
    every delegated entry in force that was sealed to it, with what it needs beside the
    ciphertext (whose, which provider, the git identity) and the machines still waiting,
    so it can re-seal for them. Empty for any machine that does not run the agent."""
    if device_key is None or not device_key.ecdh_jkt:
        return {}
    out = {}
    facts = None
    for entry in delegated_entries(agent):
        if not serves(entry, agent):
            continue
        if not holds(entry.value_zk, device_key):
            continue
        # Which machines run the agent, read once for every entry: asked of each key
        # alone, each machine cost a read of its runner's flags.
        facts = facts or device_keys.serving_facts([agent])
        # Sealed to it once is not enough: it must still be a machine this entry's person
        # lets hold it (a laptop of someone else's never is, whatever it was sealed to).
        if device_key.pk not in {k.pk for k in entry_devices(entry, agent, facts)}:
            continue
        out[entry.name] = {
            "value_zk": entry.value_zk,
            "provider": entry.provider,
            "identity": entry.identity or {},
            "delegated_by_email": entry.delegated_by.email if entry.delegated_by_id else "",
            "waiting": [{"kind": "device", "target": k.ecdh_jkt, "public_jwk": k.ecdh_public_jwk,
                         "runner_name": k.runner.name} for k in waiting_machines(entry, agent, facts)],
        }
    return out


def withheld_payload(agent) -> list[dict]:
    """What a read that gets no delegated credential is told about them: each one in force,
    whose it is and which provider — never a value — so someone using the agent on their
    own machine knows to use their own account for it (`canopy agent use` says so)."""
    return [{"name": e.name, "provider": e.provider, "label": label(e, agent),
             "delegated_by_email": e.delegated_by.email if e.delegated_by_id else "",
             "use": f"{e.provider or e.name}: {authority.stance(authority.DIRECT, authority.DELEGATED).why}"}
            for e in delegated_entries(agent) if serves(e, agent)]


def label(entry, agent) -> str:
    """"GitHub · delegated by Jonathan Jackson" — or "the agent's own" — plus what the
    provider said about expiry, or that a machine found it no longer works."""
    if not is_delegated(entry, agent):
        if entry.account == VaultEntryAccount.DELEGATED and entry.delegated_by_agent_id:
            return f"{PROVIDER_NAMES.get(entry.provider) or entry.provider} · {agent.slug}'s own account"
        return f"{agent.slug}'s own"
    provider = PROVIDER_NAMES.get(entry.provider) or entry.provider or "Credential"
    # A lending agent is said by its account: a reader here may not be someone who can see that agent.
    who = ((entry.identity or {}).get("email", "another agent") if entry.delegated_by_agent_id else
           (entry.delegated_by.get_full_name() or entry.delegated_by.email) if entry.delegated_by_id else "?")
    out = f"{provider} · delegated by {who}"
    if any(not c.get("ok", True) for c in entry.checks or []):
        return out + " · no longer works — replace it"
    if entry.provider_expires_at:
        verb = "expired" if entry.provider_expires_at <= timezone.now() else "expires"
        out += f" · {provider} says it {verb} {entry.provider_expires_at:%-d %b %Y}"
    return out


def describe(entry, agent) -> dict:
    """Never a secret: what a screen shows of one delegated entry."""
    return {
        "name": entry.name,
        "account": entry.account,
        "label": label(entry, agent),
        "provider": entry.provider,
        "identity": entry.identity or {},
        "delegated_by_email": entry.delegated_by.email if entry.delegated_by_id else "",
        "delegated_by_agent": entry.delegated_by_agent.slug if entry.delegated_by_agent_id else "",
        "purpose": entry.purpose,
        "provider_expires_at": entry.provider_expires_at,
        "checks": entry.checks or [],
        "checked_at": entry.checked_at,
        "checked_by": entry.checked_by,
        "machines": machines_that_can_open(entry),
        "waiting": sorted(k.runner.name for k in waiting_machines(entry, agent)),
        "in_force": serves(entry, agent),
        "updated_at": entry.updated_at,
    }


# ---- a machine that holds it, re-sealing for a new one -------------------------------

def _recipient_rows(entry, agent, devices=None, keysets: dict | None = None) -> list[dict]:
    """Everyone `entry` may be sealed to now, with their public keys: the machines that
    run `agent` (`devices`, when the caller read `entry_devices` already), and its
    person when they have a vault key."""

    devices = entry_devices(entry, agent) if devices is None else devices
    from apps.harness import canopy_release  # noqa: PLC0415 — harness imports agents

    # Beside each P-256 key, what a writer that seals RSA needs, as `zk_endorse.recipients`
    # serves it: the RSA key and kid, the policy list, and whether the machine reads zk-v3.
    kem = crypto_policy.policy()["kem"]
    out = [{"kind": "device", "target": k.ecdh_jkt, "public_jwk": k.ecdh_public_jwk,
            "runner_name": k.runner.name, "kem_algs": kem[crypto_policy.device_principal(k)],
            **({"rsa_public_jwk": k.rsa_public_jwk, "rsa_kid": k.rsa_kid} if k.rsa_ready else {}),
            "reads_v3": canopy_release.reads_vault_v3(k.runner.health)} for k in devices]
    if keysets is not None:
        ks = keysets.get(entry.delegated_by_id)
    else:
        ks = UserVaultKeyset.objects.filter(user_id=entry.delegated_by_id).first() if entry.delegated_by_id else None
    if ks is not None:
        out.append({"kind": "member", "target": str(ks.user_id), "public_jwk": ks.public_jwk,
                    "runner_name": "", "kem_algs": kem[crypto_policy.PERSON],
                    **({"rsa_public_jwk": ks.rsa_public_jwk, "rsa_kid": ks.rsa_kid,
                        "rsa_binding": ks.rsa_binding} if ks.rsa_kid else {})})
    return out


def _held_by(runner) -> list:
    """The delegated entries sealed to one of this box's active machines: the only ones
    it can open, so the only ones it can keep. One read of the box's keys and one of the
    delegated entries; the sealed envelope names its recipients without a query."""

    keys = RunnerDeviceKey.objects.filter(runner=runner, status=RunnerDeviceKey.ACTIVE).exclude(ecdh_jkt="")
    mine = set().union(*(zk.device_targets(k) for k in keys))
    if not mine:
        return []
    return [e for e in (AgentCredential.objects.filter(account=VaultEntryAccount.DELEGATED)
                        .only("pk", "agent_id", "value_zk"))
            if mine & zk_seal.sealed_targets(e.value_zk)]


def keeper_work(runner) -> list[dict]:
    """For each delegated entry this box holds (sealed to one of its keys, in force, for an
    agent it runs) that a machine is still waiting for: what the box needs to re-seal it —
    the stored value, everyone it may be sealed to, which of them wait, and the
    endorsements it checks a waiting machine against. canopy-web only lists; the box
    decides whom to trust (`canopy vault zk keep`).

    Runners poll this, so it asks about the agents of the entries sealed to this box
    (`_held_by`) and nobody else's, with the fleet read once for all of them."""

    held = _held_by(runner)
    if not held:
        return []
    held_pks = {e.pk for e in held}
    agents = list(Agent.objects.filter(pk__in={e.agent_id for e in held}))
    facts = device_keys.serving_facts(agents)
    # Each agent vault's floor (`Vault.kem_floor`), in one read.
    floors = dict(Vault.objects.filter(agent__in=agents).exclude(kem_floor={}).values_list("agent_id", "kem_floor"))
    # Every agent's keys, members and endorsements, and every entry and its person's key,
    # read once for all of them: one agent at a time this was a handful of reads each.
    zk.prime(agents, facts)
    entries: dict = {a.pk: [] for a in agents}
    for entry in (AgentCredential.objects.filter(agent__in=agents, account=VaultEntryAccount.DELEGATED,
                                                 pk__in=held_pks)
                  .select_related("delegated_by", "delegated_by_agent")):
        if entry.delegated_by_agent_id != entry.agent_id:
            entries[entry.agent_id].append(entry)
    people = {e.delegated_by_id for rows in entries.values() for e in rows if e.delegated_by_id}
    keysets: dict = {}
    for ks in UserVaultKeyset.objects.filter(user_id__in=people).order_by("pk") if people else ():
        keysets.setdefault(ks.user_id, ks)
    out = []
    for agent in agents:
        for entry in entries[agent.pk]:
            devices = entry_devices(entry, agent, facts)
            mine = [k for k in devices if k.runner_id == runner.pk]
            if not mine:
                continue
            holder = next((k for k in mine if holds(entry.value_zk, k)), None)
            waiting = [k.ecdh_jkt for k in devices if not holds(entry.value_zk, k)]
            # After a rotation campaign rotated the agent's vault, a machine with an RSA key
            # that holds this entry only under an alg the vault's floor leaves out waits too:
            # the keeper's re-seal moves it to zks3 with an RSA entry for it.
            waiting += _below_floor(entry, agent, devices, floors)
            if holder is None or not waiting or not serves(entry, agent):
                continue
            # A machine whose entry names only its RSA kid is offered beside the waiting ones,
            # by its ECDH key: a keeper whose CLI writes P-256 (zks1) can then keep it in the
            # re-seal, which `reseal` requires; one that writes RSA re-seals it to that key.
            sealed = zk_seal.sealed_targets(entry.value_zk)
            waiting += [k.ecdh_jkt for k in devices
                        if holds(entry.value_zk, k) and ("device", k.ecdh_jkt) not in sealed]
            out.append({
                "agent": agent.slug, "agent_id": str(agent.pk), "name": entry.name,
                "device_jkt": holder.ecdh_jkt, "value_zk": entry.value_zk,
                "expect": vault_engine.value_digest(entry.value_zk),
                "recipients": _recipient_rows(entry, agent, devices, keysets), "waiting": waiting,
                "endorsements": [{**e, "agent_id": str(agent.pk)} for e in zk_endorse.endorsements(agent, facts)],
                "reseal_path": f"/api/harness/runners/{runner.pk}/vault-keeper/{agent.slug}/delegated/{entry.name}",
                "_holder": holder,
            })
    records = _vault_records(runner, {w["agent_id"]: w.pop("_holder") for w in out}, agents)
    for w in out:
        w["record"] = records.get((w["agent_id"], w["device_jkt"]))
    return out


def _below_floor(entry, agent, devices, floors: dict) -> list[str]:
    """ECDH thumbprints of the machines with an approved RSA key that hold `entry` only under
    an alg the agent vault's floor (`Vault.kem_floor`, set by a rotation campaign; `floors`:
    by agent id) leaves out."""
    floor = floors.get(agent.pk) or {}
    if not floor:
        return []
    entries = zk_seal.sealed_entries(entry.value_zk)
    out = []
    for k in devices:
        if not (k.rsa_ready and holds(entry.value_zk, k)):
            continue
        allowed = floor.get(crypto_policy.device_principal(k)) or []
        names = zk.device_targets(k)
        if not any((kind, target) in names and alg in allowed for kind, target, alg in entries):
            out.append(k.ecdh_jkt)
    return out


def _vault_records(runner, holders: dict, agents) -> dict:
    """{(agent id, holder thumbprint): what this box needs to read the agent vault's signed
    record}: its own copy of the vault key at the current kv (made to the same ECDH key
    that opens the credential), the record's ciphertext, the withdrawn charters and the
    key successions — the same the vault keeper's work carries (`vault_keeper.work`).
    The box verifies the record itself; a fleet charter counts for a waiting machine only
    from there. Only for agents whose key this box already holds; nothing it could not
    already read. One read of the box's wraps, one of the successions, one per tree."""
    from apps.harness import fleet_charters  # noqa: PLC0415 — harness imports agents
    from apps.harness.fleets import tree_root  # noqa: PLC0415 — harness imports agents

    from . import vault_keeper, vault_members  # noqa: PLC0415 — vault_keeper is heavier

    by_pk = {str(a.pk): a for a in agents}
    wanted = {aid: h for aid, h in holders.items() if aid in by_pk and by_pk[aid].zk_kv}
    if not wanted:
        return {}
    wraps: dict = {}
    for w in (AgentVaultWrap.objects
              .filter(kind=AgentVaultWrap.DEVICE, device_key__runner=runner,
                      device_key__status=RunnerDeviceKey.ACTIVE, agent_id__in=[int(a) for a in wanted])
              .select_related("device_key")):
        a = by_pk[str(w.agent_id)]
        if w.kv == a.zk_kv and w.device_key.ecdh_jkt == wanted[str(w.agent_id)].ecdh_jkt:
            wraps.setdefault(str(w.agent_id), w)
    if not wraps:
        return {}
    succ = vault_keeper.all_successions()
    withdrawn: dict = {}
    out = {}
    for aid, w in wraps.items():
        agent = by_pk[aid]
        vault = vault_members.vault_for_agent(agent)
        root = tree_root(agent.workspace_id)
        if root not in withdrawn:
            withdrawn[root] = fleet_charters.withdrawn_sigs(root)
        out[(aid, w.device_key.ecdh_jkt)] = {
            "kv": agent.zk_kv, "device_key": str(w.device_key_id), "wrap": w.wrap,
            "pins": vault_keeper.pins_of(vault), "withdrawn": withdrawn[root],
            "successions": vault_keeper.successions_of(vault, succ)}
    return out


def reseal(agent, name: str, *, value_zk: str, expect: str, runner) -> list[str]:
    """Replace a delegated entry's sealed value with one a machine that opened it made,
    sealed to more machines. Every recipient must still be eligible (a machine that runs
    the agent, or the person it came from); every one it was sealed to that still is must
    stay; the writer — this runner — must have held it and must still. `expect` is the
    digest of the value it opened, checked under the agent's lock, so two keepers racing
    make one write. Returns the machines it is now sealed to."""


    value_zk = zk_seal.check_sealed_value(value_zk, name)
    with transaction.atomic():
        zk._locked(agent)
        entry = delegated_entries(agent).filter(name=name).first()
        if entry is None or not serves(entry, agent):
            raise ZkError(404, "not_found", f"{agent.slug} has no delegated credential {name}")
        if vault_engine.value_digest(entry.value_zk) != (expect or "").strip().lower():
            raise ZkError(409, "zk_value_changed", f"{name} changed since you read it")
        eligible = entry_devices(entry, agent)
        allowed = allowed_targets(eligible, entry.delegated_by_id)
        old, given = zk_seal.sealed_targets(entry.value_zk), zk_seal.sealed_targets(value_zk)
        mine = [k for k in eligible if k.runner_id == runner.pk]
        if not any(holds(entry.value_zk, k) for k in mine) or not any(holds(value_zk, k) for k in mine):
            raise ZkError(403, "zk_not_a_holder", f"this runner holds no copy of {agent.slug}'s {name}")
        stray = sorted(t for _, t in given - allowed)
        if stray:
            raise ZkError(422, "zk_invalid_target",
                          f"{name} may be sealed only to the machines that run {agent.slug}: {', '.join(stray)}")
        # Per machine, under either of its names: a keeper that writes P-256 keeps a machine
        # sealed to its RSA kid by its ECDH key.
        person = {t for t in old & allowed if t[0] == "member"}
        if (any(holds(entry.value_zk, k) and not holds(value_zk, k) for k in eligible)
                or not person <= given):
            raise ZkError(422, "zk_rewrap_required", f"{name} must stay sealed to every machine that holds it")
        check_write(agent, name, value_zk, eligible, entry.delegated_by)
        entry.value_zk = value_zk
        entry.save(update_fields=["value_zk", "updated_at"])
    return machines_that_can_open(entry)


# ---- dropping machines that may no longer hold it ------------------------------------

def prune(entry, agent) -> list[str]:
    """Drop from `entry`'s sealed value every recipient that may no longer hold it: a
    machine that is not one of `entry_devices` (retired, its owner no longer an admin,
    or a laptop of someone other than its person) and any person but its own. Each
    recipient has its own ciphertext, so this edits the envelope and decrypts nothing.
    A machine that opened it before keeps what it saw: its person replaces the token at
    the provider for that. Returns the runner names dropped; empty when nothing changed."""

    allowed = allowed_targets(entry_devices(entry, agent), entry.delegated_by_id)
    kept, dropped = zk_seal.keep_only(entry.value_zk, allowed)
    if not dropped:
        return []
    with transaction.atomic():
        zk._locked(agent)
        fresh = type(entry).objects.select_for_update().get(pk=entry.pk)
        if fresh.value_zk != entry.value_zk:
            return prune(fresh, agent)
        # Even when that leaves no machine: the panel then says nothing can open it, which
        # is true, and is better than a copy only a machine that may not hold it opens.
        fresh.value_zk = kept
        fresh.save(update_fields=["value_zk", "updated_at"])
    jkts = [t for kind, t in dropped if kind == "device"]
    names = dict(RunnerDeviceKey.objects.filter(ecdh_jkt__in=jkts).values_list("ecdh_jkt", "runner__name"))
    names.update(RunnerDeviceKey.objects.filter(rsa_kid__in=jkts).values_list("rsa_kid", "runner__name"))
    return sorted({names.get(t, t) for t in jkts} | {f"person {t}" for kind, t in dropped if kind == "member"})
