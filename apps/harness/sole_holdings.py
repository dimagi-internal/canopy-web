"""What only a leaving machine can open: the vault values and lent tokens that are lost when it goes.

canopy-web stores ciphertext no key of its own opens. Each value is sealed to machines' device
keys and people's vault keys, so when the last of those goes the value is gone, while every page
still shows it as set. `of` names those values before a person retires a machine, a fleet or a
fleet's tree; the routes refuse (`refuse_loss`) until the person accepts the loss, and `record`
says in the event log what an accepted retirement cost.

**What the leaving machines hold** is what is sealed to their keys, whether or not they still run
the agent: a careful person routes the work elsewhere first, and the token stays behind.

**What saves a value** is somebody left who can open it AND be given it:

* another machine that is up, or that its fleet can start (`accounts.can_come_up`), and that the
  agent (or vault) still lets hold it. Not one on its way out as well (`_stays`);
* the fleet itself, when it stays: every machine it starts later holds the fleet's one key. For a
  value under a vault key the fleet must also keep a copy of that key (`vault_wraps`);
* a person: a member of the vault with a copy of its key, or its recovery code. NOT for a token
  somebody lent an agent: no page opens one for a person, so nobody could seal it to another
  machine, and its lender gives it again.

Read here: agents' values and lent tokens (`AgentCredential`), workspace vaults (`VaultSecret`),
pool slots' secrets (`CapabilitySlotData`) and the AWS keys agents stand for (`AwsSealedKey`).
Left out: OAuth connections (always sealed to their owner too, `connections.recipients`), a chat's
handed-over secrets (`SessionSecret`: a hand-off its person still holds) and what lives for
minutes (mints, AWS sessions).

A machine that is already gone is never held up: `fleets._retire_gone` only records (`record_gone`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from django.apps import apps as django_apps
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.api.errors import ProblemError
from apps.workspaces import services as wsvc

from . import device_keys, fleet_rsa
from .models import Runner, RunnerDeviceKey, RunnerFleet, RunnerFleetTree, RunnerLeave

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Holding:
    """One value nobody else can open. Its name, never the value."""

    name: str
    #: The agent whose value it is, or every agent a workspace vault serves.
    agents: list = field(default_factory=list)
    vault: object = None  # the workspace vault, for one of its values
    lent: bool = False
    lent_by: str = ""


# ---- who goes, who stays ------------------------------------------------------------------

def on_its_machine(runner) -> list[Runner]:
    """`runner` and every other live runner of the same machine."""
    if not runner.machine_id:
        return [runner]
    return list(Runner.objects.filter(machine_id=runner.machine_id).exclude(status=Runner.RETIRED))


def _on_the_same_box(runner) -> list[Runner]:
    """`on_its_machine`, and the runners that never said which machine they are on but report the same host. A guess:
    good for warning about a loss, never for retiring anything."""
    out = on_its_machine(runner)
    if not runner.host:
        return out
    same = Runner.objects.filter(host=runner.host, owner_id=runner.owner_id).exclude(status=Runner.RETIRED)
    if runner.machine_id:
        same = same.filter(machine_id="")
    return out + [r for r in same if r not in out]


def _names_of_holder(holder) -> set[tuple[str, str]]:
    """The names a value sealed to this fleet's (or tree's) one key may carry (`zk.device_targets`)."""
    out = {("device", device_keys.thumbprint(holder.ecdh_public_jwk))} if holder.ecdh_public_jwk else set()
    if fleet_rsa.approved(holder):
        out.add(("device", fleet_rsa.kid_of(holder)))
    return out


def _stays(runner) -> bool:
    """Not itself on its way out: its machine being emptied, through whichever of its runners, or of a fleet or tree already retired, whose machines answer
    until they are deleted."""
    return not (RunnerLeave.objects.filter(runner__in=_on_the_same_box(runner)).exists()
                or (runner.fleet_id and runner.fleet.status != RunnerFleet.ACTIVE)
                or (runner.fleet_tree_id and runner.fleet_tree.status != RunnerFleetTree.ACTIVE))


class _Leaving:
    """The leaving runners and fleets, and the ones that stay."""

    def __init__(self, runners, holders):
        from apps.agents.credentials import zk  # noqa: PLC0415 — agents imports harness

        self.runner_ids = {r.pk for r in runners}
        self.holders = list(holders)
        going = {(type(h), h.pk) for h in self.holders}
        self.keys = list(RunnerDeviceKey.objects.filter(runner__in=self.runner_ids, status=RunnerDeviceKey.ACTIVE)
                         .exclude(ecdh_jkt=""))
        self.targets = set().union(*(zk.device_targets(k) for k in self.keys),
                                   *(_names_of_holder(h) for h in self.holders))
        self.staying = [h for model in (RunnerFleet, RunnerFleetTree)
                        for h in model.objects.filter(status=model.ACTIVE) if (model, h.pk) not in going]
        # A tree goes when its fleet does.
        gone_fleets = {pk for model, pk in going if model is RunnerFleet}
        self.staying = [h for h in self.staying if getattr(h, "fleet_id", None) not in gone_fleets]

    def another(self, allowed, opens) -> bool:
        """Does a machine that stays, among those `allowed` to hold the value, open it?"""
        from apps.agents.credentials import accounts  # noqa: PLC0415 — agents imports harness

        return any(k.runner_id not in self.runner_ids and opens(k) and _stays(k.runner)
                   and accounts.can_come_up(k.runner) for k in allowed)

    def a_fleet(self, allowed, opens) -> bool:
        """Does a fleet that stays, one of whose machines is `allowed` to hold the value, open it?"""
        from apps.agents.credentials import zk  # noqa: PLC0415 — agents imports harness

        may = set().union(*(zk.device_targets(k) for k in allowed))
        return any(_names_of_holder(h) & may and opens(h) for h in self.staying)


# ---- the list -----------------------------------------------------------------------------

def of(runners, holders=()) -> list[Holding]:
    """Every value that only `runners`, retired together, and the fleets or trees `holders`
    can open. In the order a person reads them: by agent, then name."""
    gone = _Leaving(runners, holders)
    if not gone.targets:
        return []
    out = _sealed(gone) + _under_agent_keys(gone) + _under_vault_keys(gone)
    return sorted(out, key=lambda h: (h.vault is not None, [a.slug for a in h.agents], h.name))


def _sealed_values():
    """`(agent, name, value, its AgentCredential or None)` for every value sealed straight to its readers."""
    from apps.agents.credentials import zk  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import AgentCredential, AwsSealedKey  # noqa: PLC0415 — as above

    for e in (AgentCredential.objects.filter(zk._sealed_q())
              .select_related("agent", "delegated_by", "delegated_by_agent")):
        yield e.agent, e.name, e.value_zk, e
    for k in AwsSealedKey.objects.filter(agent__isnull=False).select_related("agent"):
        yield k.agent, f"AWS key for {k.role}", k.value_zk, None
    # By name: a pool's slots are a feature above this layer (ARCHITECTURE.md).
    slots = django_apps.get_model("capabilities", "CapabilitySlotData")
    for s in slots.objects.filter(capability__retired_at__isnull=True).select_related("capability__agent"):
        for key, value in (s.secret_zk or {}).items():
            yield s.capability.agent, f"{s.capability.name}/{s.slot}/{key}", value, None


def _sealed(gone: _Leaving) -> list[Holding]:
    from apps.agents.credentials import accounts, zk, zk_seal  # noqa: PLC0415 — agents imports harness

    held = [(agent, name, to, entry) for agent, name, value, entry in _sealed_values()
            if (to := zk_seal.sealed_targets(value)) & gone.targets]
    if not held:
        return []
    facts = device_keys.serving_facts(list({agent.pk: agent for agent, *_ in held}.values()))
    now = timezone.now()
    out = []
    for agent, name, to, entry in held:
        lent = entry is not None and accounts.is_delegated(entry, agent)
        if lent:
            ended = entry.provider_expires_at is not None and entry.provider_expires_at <= now
            if ended or not accounts.serves(entry, agent):
                continue  # already no use to anybody
            allowed = accounts.entry_devices(entry, agent, facts)
        else:
            allowed = zk.eligible_device_keys(agent, facts)
            members = {("member", str(pk)) for pk in zk.member_ids(agent, facts)}
            if to & members:
                continue
        if (gone.another(allowed, lambda k, to=to: bool(zk.device_targets(k) & to))
                or gone.a_fleet(allowed, lambda h, to=to: bool(_names_of_holder(h) & to))):
            continue
        out.append(Holding(name=name, agents=[agent], lent=lent, lent_by=_lender(entry) if lent else ""))
    return out


def _lender(entry) -> str:
    if entry.delegated_by_agent_id:  # said by its account: a reader may not see that agent
        return (entry.identity or {}).get("email", "")
    return entry.delegated_by.email if entry.delegated_by_id else ""


def _kept_by_a_fleet(gone: _Leaving, vault, kv: int, allowed) -> bool:
    return vault is not None and gone.a_fleet(
        allowed, lambda h: (h.vault_wraps or {}).get(str(vault.pk), {}).get("kv") == kv)


def _fleet_copies(gone: _Leaving) -> set[str]:
    """The vaults a leaving fleet keeps a copy of the key to."""
    return {vid for h in gone.holders for vid in (h.vault_wraps or {})}


def _under_agent_keys(gone: _Leaving) -> list[Holding]:
    """Agents' own values, under a vault key whose last copies are leaving."""
    from apps.agents.credentials import vault_members, zk  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import Agent, AgentCredential, AgentVaultWrap, Vault  # noqa: PLC0415 — as above

    held = set(AgentVaultWrap.objects.filter(kind=AgentVaultWrap.DEVICE, device_key__in=gone.keys,
                                             kv=F("agent__zk_kv")).values_list("agent_id", flat=True))
    held |= set(Vault.objects.filter(pk__in=_fleet_copies(gone), agent__isnull=False)
                .values_list("agent_id", flat=True))
    agents = list(Agent.objects.filter(pk__in=held, zk_kv__gt=0))
    if not agents:
        return []
    facts = device_keys.serving_facts(agents)
    out = []
    for agent in agents:
        names = (AgentCredential.objects.filter(agent=agent, value_zk__startswith=zk.ZK_PREFIX)
                 .values_list("name", flat=True))
        if not names or zk.copies(agent)[0]:
            continue
        wraps = list(AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv))
        if any(w.kind == AgentVaultWrap.RECOVERY for w in wraps):
            continue
        allowed, with_copy = zk.eligible_device_keys(agent, facts), {w.device_key_id for w in wraps}
        if (gone.another(allowed, lambda k, ok=with_copy: k.pk in ok)
                or _kept_by_a_fleet(gone, vault_members.vault_for_agent(agent), agent.zk_kv, allowed)):
            continue
        out += [Holding(name=n, agents=[agent]) for n in names]
    return out


def _under_vault_keys(gone: _Leaving) -> list[Holding]:
    """Workspace vaults' values, under a key whose last copies are leaving."""
    from apps.agents.credentials import workspace_vaults  # noqa: PLC0415 — agents imports harness
    from apps.agents.models import Vault, VaultKeyWrap  # noqa: PLC0415 — as above

    held = set(VaultKeyWrap.objects.filter(kind=VaultKeyWrap.DEVICE, device_key__in=gone.keys, kv=F("vault__kv"))
               .values_list("vault_id", flat=True)) | _fleet_copies(gone)
    out = []
    for vault in Vault.objects.filter(pk__in=held, kind=Vault.WORKSPACE, kv__gt=0).prefetch_related("secrets"):
        names = [s.name for s in vault.secrets.all()]
        if not names or workspace_vaults.copies(vault)[0]:
            continue
        wraps = list(VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv))
        if any(w.kind == VaultKeyWrap.RECOVERY for w in wraps):
            continue
        allowed, with_copy = workspace_vaults.eligible_device_keys(vault), {w.device_key_id for w in wraps}
        if (gone.another(allowed, lambda k, ok=with_copy: k.pk in ok)
                or _kept_by_a_fleet(gone, vault, vault.kv, allowed)):
            continue
        agents = workspace_vaults.attached_agents(vault)
        out += [Holding(name=n, agents=agents, vault=vault) for n in names]
    return out


# ---- what a person is told ------------------------------------------------------------------

def shown_to(user, holdings: list[Holding]) -> dict:
    """The list as `user` may read it (`SoleHoldingsOut`): an agent's names to members of its
    workspace, as its credential status is, and a workspace vault's to the vault's people. The
    rest is counted: whoever retires a machine may not see every agent it runs."""
    from apps.agents.credentials import vault_members  # noqa: PLC0415 — agents imports harness

    mine = wsvc.user_workspace_slugs(user)
    roles = {h.vault.pk: vault_members.role_of(h.vault, user) for h in holdings if h.vault is not None}
    rows = []
    for h in holdings:
        seen = [a.slug for a in h.agents if a.workspace_id in mine]
        if roles.get(h.vault.pk) if h.vault is not None else seen:
            rows.append({"agents": seen, "vault": h.vault.name if h.vault is not None else "", "name": h.name,
                         "lent": h.lent, "lent_by": h.lent_by})
    return {"holdings": rows, "hidden": len(holdings) - len(rows)}


def _sentence(shown: dict) -> str:
    by: dict[str, list[str]] = {}
    for h in shown["holdings"]:
        whose = f"vault {h['vault']}" if h["vault"] else ", ".join(h["agents"])
        by.setdefault(whose, []).append(h["name"] + (f" (lent by {h['lent_by']})" if h["lent_by"] else ""))
    parts = [f"{whose}: {', '.join(names)}" for whose, names in by.items()]
    if n := shown["hidden"]:
        parts.append(f"{n} more of agents or vaults you cannot see")
    return "; ".join(parts)


def refuse_loss(user, what: str, runners, holders=(), *, accept_loss: bool) -> list[Holding]:
    """Refuse (409 `sole_holder`) to let `what` go while it alone can open something, unless the
    person accepts the loss. -> what is lost, for `record`."""
    lost = of(runners, holders)
    if not lost or accept_loss:
        return lost
    shown = shown_to(user, lost)
    n = len(lost)
    raise ProblemError(
        409, "This machine alone can open some secrets",
        type_="https://canopy.dimagi.com/problems/sole-holder",
        detail=(f"Nothing was changed. Only {what} can open {n} secret{'' if n == 1 else 's'}, and "
                f"{'it is' if n == 1 else 'they are'} lost when it goes: {_sentence(shown)}. First let another "
                "running machine of the agent get a copy (route the agent to it as well and wait a few minutes), "
                "or have each one given again. Or accept the loss (accept_loss)."),
        members={"error": "sole_holder", **shown})


def left_behind(user, runner) -> tuple[dict, str]:
    """For a machine being emptied: what it alone can still open, and the sentence that says so ("" when nothing).
    The box goes whole, so another runner on it saves nothing."""
    shown = shown_to(user, of(_on_the_same_box(runner)))
    if not shown["holdings"] and not shown["hidden"]:
        return shown, ""
    return shown, (f"Do not terminate the box yet: it alone can open some secrets, and they are lost with it: "
                   f"{_sentence(shown)}. Route each agent to another running machine as well and wait a few "
                   "minutes, or have each one given again.")


def record(lost: list[Holding], what: str, *, by: str = "", who: str = "") -> None:
    """One event per agent, in its own workspace, and one per vault, which is told only how many:
    a workspace's members read its events, a vault's names are its people's."""
    from apps.events import services as events  # noqa: PLC0415 — as the retire route

    groups: dict = {}
    for h in lost:
        groups.setdefault(h.vault or h.agents[0], []).append(h.name)
    who = who or (f"{by} retired {what} and accepted the loss" if by else f"{what} is gone")
    for owner, names in groups.items():
        vault = not hasattr(owner, "slug")
        said = f"{len(names)} secret(s) of a workspace vault" if vault else f"{owner.slug}'s {', '.join(names)}"
        events.record([{
            "source": "harness.runners", "kind": "runner.secrets_lost", "level": "warning",
            "summary": f"{who}: nobody can open {said} any more. Each has to be given again.",
            "payload": {"machine": what, **({"vault": str(owner.pk), "count": len(names)} if vault
                                            else {"agent": owner.slug, "names": names})},
        }], workspace=owner.workspace)


def record_gone(runner) -> None:
    """A fleet's machine is gone: record what went with it, and never raise. While its fleet and
    tree stay, nothing did (the next machine holds the same key), which is every daily replacement."""
    tree = runner.fleet_tree
    if runner.fleet is None or (runner.fleet.status == RunnerFleet.ACTIVE
                                and (tree is None or tree.status == RunnerFleetTree.ACTIVE)):
        return
    try:
        with transaction.atomic():
            record(of([runner]), runner.name)
    except Exception:  # noqa: BLE001 — the machine is gone whatever this says
        logger.exception("could not say what went with runner %s", runner.pk)
