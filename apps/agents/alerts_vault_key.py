"""Alert source `vault_key_missing`: an approved machine was refused an agent's secrets
because it was never given that agent's vault key, so the agent's turns there fail.

ONE alert per MACHINE (its device key), naming every agent it is waiting on: one fleet
box joining for six zero-knowledge agents is one problem and one email, not six.

Raised from the refusals themselves: a `zk-wrap-missing` row in
`AgentCredentialAlert` (`zk.device_wrap_missing`) seen within `RECENT`. It is still
true while the key is active and holds no device wrap at the agent's current `kv`,
and nobody but a keeper is needed (`zk.wrap_route` is not `keeper`). So it resolves
on its own the moment the key arrives, which is how the person's Confirm access (or
an admin's Give access) closes it. `zk.device_wrap_missing` also raises it at once
(`alerts.raise_now`), so the first turn's refusal and the alert agree.

Who can end the wait, per agent (`zk.wrap_route`):

* `person` — the person the machine works for holds a vault key: they sign for it
  (Confirm access, one passkey touch) and a keeper passes the key on. Action
  `confirm`, a link to that machine's row under Settings → Your runners
  (`api_device_keys.approve_path`), offered to that person only.
* `admin` — only an admin's grant reaches it: action `give`, a link to the agent's
  approved machines (Security → Device keys), offered to the agent's admins.

A runner fleet's machine is given access with its whole fleet, once, on the fleet page's
Agents section (`give_path`), not machine by machine.

Both close it (the next reconcile no longer reports it). Dismiss is offered to anyone
who holds one of them. The fingerprint is the set of waiting agents, so a dismissed
alert comes back when another agent starts waiting on the same machine.
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.contrib.auth import get_user_model
from django.utils import timezone

from apps.attention.alerts import DISMISS, Action, Raise
from apps.harness.api_device_keys import approve_path
from apps.harness.fleets import agents_page_path
from apps.harness.machine_names import fleet_name
from apps.harness.models import RunnerDeviceKey
from apps.workspaces import links as wslinks

from .credentials import vault_members, zk
from .models import Agent, AgentCredentialAlert, AgentVaultWrap

KIND = "vault_key_missing"
SEVERITY = "blocking"
HANDLER = "people"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("confirm", "give")
#: How far back a refusal still names a machine as waiting. Past it, a machine
#: nobody runs the agent on any more stops being reported.
RECENT = dt.timedelta(days=7)
#: The `AgentCredentialAlert.kind` a missing wrap is recorded under.
REFUSAL = "zk-wrap-missing"


def agent_keys_path(agent) -> str:
    return f"/w/{agent.workspace_id}/agents/{agent.slug}/settings/security#cred-device-keys"


def give_path(key, agent) -> str:
    """Where `agent`'s admin gives `key`'s machine access: a runner fleet's machine is let in
    with the whole fleet, once, on the fleet page's Agents section; any other machine from
    the agent's approved machines."""
    runner = key.runner
    if runner.fleet_id:
        return wslinks.scoped_path(runner.fleet.workspace_id, agents_page_path(runner))
    return agent_keys_path(agent)


def _route(agent, key) -> str:
    try:
        return zk.wrap_route(agent, key)
    except Exception:  # noqa: BLE001 - a routing hiccup reads as "an admin can fix it"
        return "admin"


def _has_wrap(agent, key) -> bool:
    return AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind=AgentVaultWrap.DEVICE,
                                         device_key=key).exists()


def _refusals(now, *, runner_ids=None):
    qs = (AgentCredentialAlert.objects.filter(kind=REFUSAL, last_seen_at__gte=now - RECENT,
                                              runner__isnull=False)
          .select_related("agent", "runner").order_by("-last_seen_at"))
    if runner_ids is not None:
        qs = qs.filter(runner_id__in=list(runner_ids))
    return qs


def waiting(key, now, *, refusals=None) -> list[tuple[Agent, str, AgentCredentialAlert]]:
    """`(agent, route, latest refusal)` for each agent `key`'s machine still waits on, by
    agent slug. Empty when the key is not active or every wait has ended."""
    if key.status != RunnerDeviceKey.ACTIVE:
        return []
    rows = refusals if refusals is not None else _refusals(now, runner_ids=[key.runner_id])
    latest: dict[int, AgentCredentialAlert] = {}
    for row in rows:
        if row.runner_id != key.runner_id:
            continue
        named = (row.context or {}).get("device_key")
        if named and named != str(key.pk):
            continue  # a refusal of another key on the same runner
        latest.setdefault(row.agent_id, row)
    out = []
    for row in latest.values():
        agent = row.agent
        if not agent.zk_kv or _has_wrap(agent, key):
            continue
        route = _route(agent, key)
        if route == "keeper":
            continue  # signed for: a keeper passes the key on within minutes
        out.append((agent, route, row))
    return sorted(out, key=lambda t: t[0].slug)


def _names(agents) -> str:
    names = [a.display_name or a.slug for a in agents]
    if len(names) <= 2:
        return " and ".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _turn_line(row) -> str:
    turn = ((row.context or {}).get("turn") or {})
    if turn.get("found") and turn.get("id"):
        return f" The last refusal was turn {turn['id']}."
    if row.turn_id:
        return f" The last refusal was turn {row.turn_id}."
    return ""


CONFIRM, GIVE = "Confirm access", "Give access"


def row_label(key, agents) -> str:
    """The button the machine's row shows its person for `agents` (`device_key_out`): an
    agent whose vault they MANAGE is granted directly (Give access, `zk_pending_agents`);
    one whose vault they are only a member of is signed for (Confirm access,
    `zk_agents_to_vouch_for`). Naming the other one sends them looking for a button that
    is not there."""
    person = get_user_model().objects.filter(pk=vault_members.person_of_device(key)).first()
    if person is not None and agents and all(a.is_admin(person) for a in agents):
        return GIVE
    return CONFIRM


def raise_for(key, now, *, refusals=None) -> Raise | None:
    """The alert `key`'s machine needs now, or None when it waits on nobody."""
    wait = waiting(key, now, refusals=refusals)
    if not wait:
        return None
    runner = key.runner
    agents = [a for a, _, _ in wait]
    by_person = [a for a, route, _ in wait if route == "person"]
    newest = max((row for _, _, row in wait), key=lambda r: r.last_seen_at)
    names = _names(agents)
    one = len(agents) == 1
    if len(by_person) == len(agents):
        label = row_label(key, by_person)
        if label == GIVE and runner.fleet_id:
            title = f"Give the {fleet_name(runner)} fleet access so it can run {names}"
            fix = ("Give access is one passkey touch in the fleet's Agents section, and it covers "
                   "every machine of the fleet, now and after replacements.")
        elif label == GIVE:
            title = f"Give {runner.name} access so it can run {names}"
            fix = ("Give access is one passkey touch on that machine's row in Settings → Your "
                   "runners.")
        else:
            title = f"Confirm {runner.name} so it can run {names}"
            fix = ("Confirm access is one passkey touch on that machine's row in Settings → Your "
                   "runners; a keeper then gives it the key within minutes.")
        url = give_path(key, by_person[0]) if label == GIVE and runner.fleet_id else approve_path(key)
    else:
        title = f"Give {runner.name} access so it can run {names}"
        fix = ("An admin of the agent gives it access from the agent's approved machines "
               "(one passkey touch)." if one else
               "Each agent's admin gives it access from that agent's approved machines (one "
               "passkey touch); Confirm access covers the ones its own person can sign for.")
        admin_agent = next(a for a, route, _ in wait if route != "person")
        url = approve_path(key) if by_person else give_path(key, admin_agent)
    body = (f"{runner.name} is approved but was never given "
            f"{'this agent' if one else 'these agents'}' vault key, so every turn it runs for "
            f"{'it' if one else 'them'} fails on its first secret read. {fix}{_turn_line(newest)}")
    workspace = runner.workspace_id or agents[0].workspace_id
    return Raise(
        subject_key=f"vault_key:{key.pk}",
        workspace=workspace,
        title=title,
        url=url,
        scopes=(f"runner:{runner.pk}", f"workspace:{workspace}", *[f"agent:{a.slug}" for a in agents]),
        body=body,
        fingerprint=",".join(a.slug for a in agents),
    )


def reconcile(now) -> list[Raise]:
    refusals = list(_refusals(now))
    runner_ids = {r.runner_id for r in refusals}
    if not runner_ids:
        return []
    keys = (RunnerDeviceKey.objects.filter(runner_id__in=runner_ids, status=RunnerDeviceKey.ACTIVE)
            .select_related("runner").order_by("created_at"))
    out = []
    for key in keys:
        r = raise_for(key, now, refusals=refusals)
        if r is not None:
            out.append(r)
    return out


def _key_of(alert):
    kind, _, pk = alert.subject_key.partition(":")
    if kind != "vault_key":
        return None
    try:
        pk = uuid.UUID(pk)
    except ValueError:
        return None
    return RunnerDeviceKey.objects.filter(pk=pk).select_related("runner").first()


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    key = _key_of(alert)
    if key is None:
        return []
    wait = waiting(key, timezone.now())
    out: list[Action] = []
    if any(route == "person" for _, route, _ in wait) and vault_members.person_of_device(key) == user.pk:
        mine = [a for a, route, _ in wait if route == "person"]
        label = row_label(key, mine)
        href = give_path(key, mine[0]) if label == GIVE and key.runner.fleet_id else approve_path(key)
        out.append(Action("confirm", label, True, href=href))
    give = next((a for a, route, _ in wait if route != "person" and a.is_admin(user)), None)
    if give is not None:
        out.append(Action("give", "Give access", True, href=give_path(key, give)))
    if out:
        out.append(DISMISS)
    return out


def perform(alert, user, action_id) -> None:
    """Both fixes are links (each needs the person's passkey in the browser)."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
