"""Tell the people who hold an agent's vault key that someone is waiting for it
(Canopy Vault Phase 2).

Under zero-knowledge, canopy-web cannot hand the vault key to a newly approved
device or a new admin — only a person who holds it can, in their browser. So
when a pending wrap target appears (`zk.pending_targets`: an ACTIVE device key
on a runner the agent routes to, or an admin with a vault keyset, with no wrap
at the current kv), every current holder who may grant it — an owner or admin
of the vault with a member wrap at that kv (a member's copy opens the vault but
grants nothing) — is told through the unified alert `vault_grant_waiting`
(`apps/agents/alerts_vault_grant.py`, the person-side twin of `vault_key_missing`): ONE
summary per person who can act, listing every wait on them across every vault, with one
link (`alerts_vault_grant.grant_all_url`), where granting is one passkey touch. This
module decides when a wait is due and what to say (`_message`); it sends no email of its
own (`_tell` keeps what it said on the row, and the sweep raises the summaries once every
due wait is recorded, so a person hears at most once per sweep).

* It is about a PERSON, never a bare machine: the admin is asked whether they
  would let this person in, which they can answer. Three cases — someone joining
  for the first time, someone with a new vault key (a changed key is what a swapped
  one looks like, so no keeper grants it), or someone the key has not reached since
  it was rotated. A machine is named as its person's ("Sunaina's machine
  DIM-SI-W021"), and is not mentioned at all while its person is waiting too:
  granting the person is the question, and one Grant pending covers both.
  A machine whose person can grant it THEMSELVES (they hold a copy of the vault's
  key — `wraps/mine`, for an agent's vault or a workspace vault) is theirs
  alone to finish: only they are told, and the other admins are not asked to vouch
  for someone who already reads the vault.
  A vault that serves only RUNNERS (their Claude credentials) has no agent to sign a
  machine under, so no keeper ever passes a machine its key: its notice says a person
  must, never that a keeper is late (`_Waiting.keepers_take_machines`).
  A fleet's machines share one key, so one grant reaches them all: the holders are
  asked about the first one that waits, and the rest fold into it (`_fleet_group`).

* After a grace period (GRACE): approving a device usually grants it in the
  same click (`approveAndGrant`), and a keeper (a canopy runner that holds the
  key, `canopy vault zk keep`) grants every endorsed target within a minute or
  two — neither may tell anyone. The alert is the fallback for what no machine
  could pass on.
* Agent vaults and workspace vaults alike (a workspace vault's link goes to its own
  page, `/w/<ws>/vaults/<id>`).
* Once per target (`ZkGrantNotice`, unique per vault/kind/target/kv); the row
  is closed when the target is wrapped or stops qualifying, which resolves its alert.
* Swept on the off-request clock (apps/common/ticks.py), at most once a minute.

BEST-EFFORT: nothing here may cost a runner its heartbeat; every entry point
swallows its own failures.
"""
from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.harness import machine_names
from apps.harness.models import RunnerDeviceKey
from apps.workspaces import links as wslinks

from ..models import Agent, AgentVaultWrap, Vault, VaultKeyWrap, ZkGrantNotice
from . import keeper_doorbell, keeper_refusals, vault_members, workspace_vaults, zk

logger = logging.getLogger(__name__)

GRACE = dt.timedelta(minutes=15)
SWEEP_EVERY_S = 60
_SWEEP_KEY = "zk-grant-notify:sweep"


def maybe_sweep(now=None) -> None:
    """Sweep at most once a minute across the fleet. Never raises."""
    try:
        if cache.add(_SWEEP_KEY, 1, timeout=SWEEP_EVERY_S):
            sweep(now)
    except Exception:  # noqa: BLE001
        logger.exception("zk grant notify: sweep failed")


@dataclass
class _Waiting:
    """One vault the sweep looks at: an agent's own, or a workspace vault."""

    what: str                      # "ace" / "the Shared vault"
    kv: int
    link: str
    where: dict                    # how its ZkGrantNotice rows are keyed: {"agent": a} | {"vault": v}
    pending: Callable[[], list]
    holders: Callable[[], list]
    had_copy: Callable[[int], bool]    # did this person ever hold a copy (any kv)?
    self_grant: Callable[[int], bool]  # may this person grant their own machine now?
    workspace: object = None           # the vault's workspace: where the confirm page lives
    vault: Vault | None = None         # its `Vault` row (an agent's too)
    # May a keeper pass this vault's key to a machine? Only with a signature made under an
    # agent the vault serves (`vault_keeper.work`).
    keepers_take_machines: Callable[[], bool] = lambda: True


def _vaults():
    for agent in Agent.objects.filter(zk_kv__gte=1).select_related("workspace"):
        yield _Waiting(agent.slug, agent.zk_kv, _link(agent), {"agent": agent},
                       partial(zk.pending_targets, agent), partial(holders, agent),
                       lambda uid, a=agent: AgentVaultWrap.objects.filter(
                           agent=a, kind="member", user_id=uid).exists(),
                       # `POST …/vault/zk/wraps/mine`: any member with a current copy.
                       lambda uid, a=agent: AgentVaultWrap.objects.filter(
                           agent=a, kv=a.zk_kv, kind="member", user_id=uid).exists(),
                       agent.workspace, vault_members.vault_for_agent(agent))
    for v in Vault.objects.filter(kind=Vault.WORKSPACE, kv__gte=1).select_related("workspace"):
        yield _Waiting(f"the {v.name} vault", v.kv,
                       wslinks.scoped_url(v.workspace, f"/vaults/{v.pk}"), {"vault": v},
                       partial(workspace_vaults.pending_targets, v), partial(workspace_holders, v),
                       lambda uid, v=v: VaultKeyWrap.objects.filter(vault=v, kind="member", user_id=uid).exists(),
                       # `POST /api/vaults/{id}/zk/wraps/mine`: any member with a current copy.
                       lambda uid, v=v: VaultKeyWrap.objects.filter(
                           vault=v, kv=v.kv, kind="member", user_id=uid).exists(),
                       v.workspace, v, lambda v=v: bool(vault_members.attached_agents(v)))


def sweep(now=None) -> int:
    """Record, notify and clear pending-grant notices, for agent vaults and workspace
    vaults alike. Returns how many were notified this pass."""

    now = now or timezone.now()
    told = 0
    asked_people: set[int] = set()  # whose summaries this sweep added waits to
    for w in _vaults():
        try:
            pending = {(t["kind"], t["target"]): t for t in w.pending()}
        except Exception:  # noqa: BLE001
            logger.exception("zk grant notify: pending targets failed for %s", w.what)
            continue
        for notice in ZkGrantNotice.objects.filter(**w.where, cleared_at__isnull=True):
            if notice.kv != w.kv or (notice.kind, notice.target) not in pending:
                notice.cleared_at = now
                notice.save(update_fields=["cleared_at"])
        # A person whose key changed waits for a PERSON: no keeper grants a changed key
        # (it is what a swapped one looks like), so tell the holders now. A keeper's report
        # says so, else their having started over with a new key (`keeper_refusals.waits`).
        waiting_people = {int(tg) for (k, tg) in pending if k == "member" and tg.isdecimal()}
        restarted = {uid: wt.at for uid, wt in
                     (keeper_refusals.waits(w.vault, waiting_people) if w.vault is not None else {}).items()
                     if wt.reason == keeper_refusals.KEY_CHANGED}
        # A fleet's machines share one key, so one grant reaches every one of them (and
        # every machine it adds later, `fleets.refresh_wraps`): ask once per fleet, not
        # once per machine. A group already asked about, in an alert still open, folds
        # the rest in; if that alert closes while others still wait, the next is asked.
        asked = {_fleet_group(n.target) for n in ZkGrantNotice.objects.filter(
            **w.where, kind="device", kv=w.kv, cleared_at__isnull=True, notified_at__isnull=False)
            if not (n.notified or {}).get("folded_into_fleet")} - {None}
        for (kind, target), t in pending.items():
            with transaction.atomic():
                notice, created = ZkGrantNotice.objects.get_or_create(
                    **w.where, kind=kind, target=target, kv=w.kv,
                    defaults={"first_seen_at": now, "label": _label(t)[:300]},
                )
                if created:
                    # Someone new is waiting: the boxes that hold this key keep now,
                    # not on their reconcile.
                    keeper_doorbell.ring(**w.where)
            new_key = restarted.get(int(target)) if kind == "member" and target.isdecimal() else None
            group = _fleet_group(target) if kind == "device" else None
            folded = bool((notice.notified or {}).get("folded_into_fleet"))
            if folded and group is not None and group not in asked:
                notice.notified_at = None  # the machine it was folded into stopped waiting
            if notice.notified_at or notice.cleared_at or (new_key is None and now - notice.first_seen_at < GRACE):
                continue
            if group is not None and group in asked:
                notice.notified = {"folded_into_fleet": _fleet_name(target)}
                notice.notified_at = now
                notice.save(update_fields=["notified", "notified_at"])
                continue
            if kind == "member":
                why = _NEW_KEY if new_key is not None else (_ROTATED if w.had_copy(int(target)) else _FIRST_TIME)
                person, machine = notice.label, ""
            else:
                person_id, person = _person_of(target)
                if person_id in waiting_people:
                    # Its person is waiting too: their notice is the question, and one
                    # Grant pending covers both. Never ask about the machine on its own.
                    notice.notified = {"folded_into_person": person}
                    notice.notified_at = now
                    notice.save(update_fields=["notified", "notified_at"])
                    continue
                why, machine = _MACHINE, t.get("runner_name") or notice.label
                if person_id is not None and w.self_grant(person_id):
                    # They can finish it themselves: tell them, and nobody else.
                    why = _OWN_MACHINE
                    notice.notified = _tell(w, notice, why=why, person=person, machine=machine,
                                            to=[_user(person_id)], fleet=_fleet_name(target))
                    notice.notified_at = now
                    notice.save(update_fields=["notified", "notified_at"])
                    asked_people |= _asked(w, notice.notified)
                    told += 1
                    asked.add(group)
                    continue
                asked.add(group)
            notice.notified = _tell(w, notice, why=why, person=person, machine=machine, new_key=new_key,
                                    fleet=_fleet_name(target) if kind == "device" else "",
                                    person_id=int(target) if kind == "member" and target.isdecimal() else None)
            notice.notified_at = now
            notice.save(update_fields=["notified", "notified_at"])
            asked_people |= _asked(w, notice.notified)
            told += 1
    # Every wait is on its row before any alert is raised, so the alert tick's reconcile and
    # this raise read the same waits. One summary per person, raised (and emailed) once here.
    if asked_people:
        try:
            from .. import alerts_vault_grant as source  # noqa: PLC0415 — the source imports this module

            source.notify_grown(asked_people)
        except Exception:  # noqa: BLE001
            logger.exception("zk grant notify: raising the summaries failed")
    return told


def _asked(w: _Waiting, told: dict) -> set[int]:
    """Who a wait just told is asked: the people it was handed to, else the vault's holders."""
    if told.get("unified") != "vault_grant_waiting" or told.get("error"):
        return set()
    to = told.get("to")
    if isinstance(to, list):
        return {int(u) for u in to}
    try:
        return {u.pk for u in w.holders()}
    except Exception:  # noqa: BLE001
        logger.exception("zk grant notify: holders failed for %s", w.what)
        return set()


def _label(t: dict) -> str:
    if t["kind"] == "device":
        return f"{t.get('runner_name') or 'a runner'} · {t.get('label') or t.get('device_kind') or 'device'}"
    return t.get("email") or "a new member"


def _admin_ids(vault) -> set[int]:
    """The vault's owners and admins: only they may grant (`vault_gates.zk_admin`)."""
    return {uid for uid, m in vault_members.members(vault).items() if vault_members.is_admin(m.role)}


def _person_of(device_pk: str) -> tuple[int | None, str]:
    """(user id, email) of the person a waiting machine works for — its runner's owner,
    else whoever approved it (`vault_members.person_of_device`)."""
    k = RunnerDeviceKey.objects.filter(pk=device_pk).select_related("runner__owner", "approved_by").first()
    if k is None:
        return None, ""
    uid = vault_members.person_of_device(k)
    user = k.runner.owner if k.runner.owner_id == uid else k.approved_by
    return uid, (user.email if user is not None else "")


def _fleet_name(device_pk: str) -> str:
    """The runner fleet a waiting machine belongs to, or ""."""
    k = (RunnerDeviceKey.objects.filter(pk=device_pk, runner__fleet__isnull=False)
         .select_related("runner__fleet", "runner__fleet_tree").first())
    return machine_names.fleet_name(k.runner) if k is not None else ""


def _fleet_group(device_pk: str) -> tuple | None:
    """The machines one grant reaches together: a fleet runner's key holds its tree's
    shared ECDH key (`fleets._runner_key`), so a copy wrapped to one opens on all of them.
    None for any other machine, which is asked about on its own."""
    k = (RunnerDeviceKey.objects.filter(pk=device_pk, runner__fleet__isnull=False).exclude(ecdh_jkt="")
         .values_list("runner__fleet_id", "runner__fleet_tree_id", "ecdh_jkt").first())
    return tuple(k) if k else None


def workspace_holders(vault) -> list:
    """`holders`, for a workspace vault."""

    ids = _admin_ids(vault)
    return [w.user for w in VaultKeyWrap.objects.filter(vault=vault, kv=vault.kv, kind="member", user_id__in=ids)
            .select_related("user") if w.user.is_active]


def holders(agent) -> list:
    """Everyone who can grant: a member wrap at the current kv, still active, and an
    owner or admin of the vault now — a copy alone makes nobody a holder, and a
    member's copy opens the vault but cannot grant (`vault_gates.zk_admin`)."""

    ids = _admin_ids(vault_members.vault_for_agent(agent))
    return [w.user for w in AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind="member",
                                                          user_id__in=ids)
            .select_related("user") if w.user.is_active]


def _link(agent) -> str:

    return wslinks.scoped_url(agent.workspace, f"/agents/{agent.slug}/settings/security#cred-zk")


_FIRST_TIME, _NEW_KEY, _ROTATED, _MACHINE, _OWN_MACHINE = (
    "first_time", "new_key", "rotated", "machine", "own_machine")


def _user(uid: int):
    return get_user_model().objects.filter(pk=uid, is_active=True).first()


def _message(w: _Waiting, why: str, person: str, machine: str, new_key, fleet: str = "",
             setup: str = "") -> tuple[str, str]:
    """(subject, the paragraph that says what happened and what to do)."""
    who = person or "Someone"
    keepers = ("A keeper (a canopy runner that holds the key) normally hands it over within a "
               "couple of minutes; none has in 15 minutes, so most likely none is online.")
    if why == _NEW_KEY:
        when = timezone.localtime(new_key).strftime("%b %-d")
        return (f"Canopy vault · {who} has a new vault key — confirm it's them before granting {w.what}",
                f"{who} created a new vault key on {when}"
                + (f" ({setup})" if setup else "") +
                f" and needs {w.what}'s key again. Keepers won't "
                f"pass the key to a changed key until an admin confirms it's really them, because a "
                f"changed key is also what a swapped one would look like. Check the fingerprint the "
                f"link shows with {who} directly (Slack or a call, not a reply to this email), then "
                f"confirm it there: one passkey touch grants every vault you manage that they wait in, "
                f"and keepers trust their new key from then on. If they didn't make it, don't confirm.")
    if why in (_OWN_MACHINE, _MACHINE) and not w.keepers_take_machines():
        # The vault holds runners' Claude credentials: handing over its key is a setup step.
        own = why == _OWN_MACHINE
        whose = "your runner" if own else (f"{person}'s runner" if person else "a runner")
        once = (f" This is once for the {fleet} fleet: machines it adds later get the key on their own."
                if fleet else "")
        return (f"Canopy vault · {whose} {machine} needs the key to its Claude credentials",
                f"{whose[0].upper()}{whose[1:]} {machine} has joined canopy but can't read its Claude "
                f"credentials yet, so it can't run any work. They are in {w.what}. No other runner can pass "
                f"on this vault's key, so {'you need to' if own else 'an admin of the vault has to'}: open "
                f"the link and grant it with one passkey touch.{once}"
                + (" Nobody else has been asked." if own else ""))
    if why == _OWN_MACHINE:
        return (f"Canopy vault · your machine {machine} is waiting for {w.what}'s key",
                f"You approved your machine {machine}, but it can't open {w.what}'s secrets yet. "
                f"{keepers} You hold {w.what}'s key, so you can hand it over yourself: open the link "
                f"and grant it with one passkey touch. Nobody else has been asked.")
    if why == _FIRST_TIME:
        return (f"Canopy vault · {who} is joining {w.what}'s vault for the first time",
                f"{who} was given access to {w.what} and is waiting for its vault key for the first "
                f"time. {keepers} If you expected {who} to join, grant it with one passkey touch. If "
                f"you didn't, find out who added them before you grant anything.")
    if why == _ROTATED:
        return (f"Canopy vault · {who} is waiting for {w.what}'s new key",
                f"{w.what}'s vault key was rotated and the new one hasn't reached {who} yet. {keepers} "
                f"Nothing about {who} has changed: grant it with one passkey touch.")
    owner = f"{person}'s" if person else "A"
    return (f"Canopy vault · {owner} machine {machine} is waiting for {w.what}'s key",
            f"{owner} machine {machine} was approved{f' by {person}' if person else ''} but can't open "
            f"{w.what}'s secrets yet. {keepers} You don't need to recognise the machine: "
            f"{person or 'its owner'} approved it with their passkey. The question is only whether "
            f"you'd let {person or 'them'} read {w.what}'s secrets on it — if so, grant it with one "
            f"passkey touch.")


def _tell(w: _Waiting, notice, *, why: str, person: str = "", machine: str = "", new_key=None,
          to: list | None = None, person_id: int | None = None, fleet: str = "") -> dict:
    """What to keep as `notice.notified` for a wait that is now due: what it says (`title`,
    `body`, `url`, the vault it is in as `what`, and who and what waits) and `unified`, the
    alert kind that tells it (`apps/agents/alerts_vault_grant.py`, one summary per person
    who can act, raised by `sweep` once every due wait is recorded). Never an email of this
    module's own. Never raises.

    `new_key`: when the person started over with a new vault key — the grant is then
    also the confirmation that the new key is theirs, so it links to the person's
    confirm page (every vault they wait in, `keeper_refusals.confirm_path`), not the
    vault. `to`: just these people, in place of every admin who holds the key (a machine
    its own person can grant)."""
    told: dict = {"unified": "", "why": why}
    try:
        from .. import alerts_vault_grant as source  # noqa: PLC0415 — the source imports this module

        setup = ""
        if why == _NEW_KEY and person_id is not None:
            setup = keeper_refusals.setup_of(person_id)
        subject, detail = _message(w, why, person, machine, new_key, fleet, setup)
        link = w.link
        if why == _NEW_KEY and person_id is not None and w.workspace is not None:
            link = wslinks.scoped_url_or_none(w.workspace, keeper_refusals.confirm_path(person_id)) or w.link
        rel = link.split("://", 1)[-1]
        rel = rel[rel.find("/"):] if "/" in rel else "/"
        workspace = getattr(w.workspace, "pk", None)
        if workspace is None:
            logger.warning("zk grant notice %s: its vault has no workspace, so no alert", notice.pk)
            return {**told, "error": "no workspace"}
        agent = w.where.get("agent")
        told.update(unified=source.KIND, title=subject.removeprefix("Canopy vault · "), body=detail, url=rel,
                    workspace=workspace, agent=getattr(agent, "slug", ""), what=w.what, person=person,
                    machine=machine, to=[u.pk for u in to if u is not None] if to is not None else None)
    except Exception:  # noqa: BLE001
        logger.exception("zk grant notice failed for %s", w.what)
        told["error"] = True
    return told
