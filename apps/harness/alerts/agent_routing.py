"""Alert source `agent_cant_run`: an agent configured so that nothing can run it.

Configuration only, never liveness. Two conditions, both read from
`topology.build` so the alert agrees with what the Topology page shows:

- the agent has no usable runner on its DEFAULT list (own or inherited). Its
  reason is the most specific true one: no routes at all; the workspace order's
  runners lack its repo (`follows.missing_repo`); their owners may not hold it
  (`follows.cannot_hold`); or the listed runners are directed-only;
- or its OWN default list names runners none of which would take its turns —
  another tenant's box, or one whose owner may not hold it — by the predicate the
  setup checklist asks (`agents.setup.runner_takers`).

A routed runner that is merely offline, stale or down is NOT a configuration
problem and raises nothing; the runner's own alerts and the unclaimable-turns
source cover what happens when work actually waits.

One alert per agent (`agent:<slug>:routing`). Its fingerprint is the computed
reason (which of the two, and the runners involved), so it changes only when the
reason does. Fixing the routing makes the next reconcile drop the condition, which
resolves the alert; that is the close path, so the only closing action is the
shared dismiss. The fix itself is a link to the agent's Settings tab, offered to
whoever may edit its routing (the `agent.work` gate its routing routes use).
"""
from __future__ import annotations

import hashlib
from datetime import timedelta

from apps.agents.models import Agent
from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces import permissions as perms
from apps.workspaces.models import Workspace

from .. import topology

KIND = "agent_cant_run"
SEVERITY = "setup"
HANDLER = "agent"
CONFIRM_WITHIN: timedelta | None = None
CLOSING_ACTION_IDS = ("routing", "dismiss")


def settings_path(workspace: str, slug: str) -> str:
    """Where an agent's routing is edited (its Settings tab). App-relative."""
    return f"/w/{workspace}/agents/{slug}/settings"


def _join(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _reason(agent: dict, runners: dict) -> tuple[str, str, str] | None:
    """`(title, details, fingerprint-reason)` if this agent cannot run, else None.

    Only DEFAULT routes (`source == ""`) count, as on the Topology page; a
    per-source or per-actor rule is an exception to the default list, not a
    list of its own. When nothing is left, the reason is the most specific
    true one: the workspace order's runners lack the repo, their owners may
    not hold the agent, or the listed runners are directed-only."""
    defaults = [r for r in agent["routes"] if r["enabled"] and r["source"] == ""]
    if any(not runners.get(r["runner_id"], {}).get("directed") for r in defaults):
        return None
    follows = agent["follows"] or {}
    name = agent["name"]

    def names(ids) -> list[str]:
        return sorted(runners[pk]["name"] for pk in ids if pk in runners)

    missing = names(follows.get("missing_repo") or [])
    if missing:
        verb = "doesn't" if len(missing) == 1 else "don't"
        ids = ",".join(str(pk) for pk in sorted(follows["missing_repo"]))
        details = f"{_join(missing)} {verb} have its repo."
        return (f"{name} cannot work: its files are not on any of its computers",
                details, f"missing-repo:{ids}")
    held = names(follows.get("cannot_hold") or [])
    if held:
        ids = ",".join(str(pk) for pk in sorted(follows["cannot_hold"]))
        details = f"{_join(held)}: their owner may not hold its turns."
        return (f"{name} cannot work: it may not use the computers it was given",
                details, f"cannot-hold:{ids}")
    directed_ids = sorted({r["runner_id"] for r in defaults} | set(follows.get("directed") or []))
    directed = names(directed_ids)
    if directed:
        ids = ",".join(str(pk) for pk in directed_ids)
        details = f"{_join(directed)}: directed turns only."
        return (f"{name} cannot work: its computers only take work sent to them by name",
                details, f"directed:{ids}")
    return f"{name} cannot work: it has no computer to run on", "No enabled default route.", "no-runner"


def _own_list_unusable(agent: dict, runners: dict) -> tuple[str, str, str] | None:
    """The agent's OWN default list names a runner, but none of them would take its
    turns by the claim's own predicates — the tenant and `runner_may_hold_agent` —
    which is what the setup checklist's runner step asks (`setup.runner_takers`).
    Without this the checklist said "Give it a runner" while no alert was raised."""
    own = [r for r in agent["routes"]
           if r["enabled"] and r["source"] == "" and not r.get("inherited")]
    if not own:
        return None
    from apps.agents.setup import runner_takers  # noqa: PLC0415 — cycle: agents.setup imports harness.routing

    row = Agent.objects.filter(slug=agent["slug"]).first()
    if row is None or runner_takers(row)[0]:
        return None
    ids = sorted({r["runner_id"] for r in own})
    listed = sorted(runners[pk]["name"] for pk in ids if pk in runners)
    subject = "it" if len(listed) == 1 else "they"
    details = (f"{_join(listed)}: {subject} can't take its turns (another workspace's runner, or its owner "
               "can't hold the agent).")
    return (f"{agent['name']} cannot work: it may not use the computers it was given",
            details,
            "unusable:" + ",".join(str(pk) for pk in ids))


def reconcile(now) -> list[Raise]:
    out: list[Raise] = []
    for root in Workspace.objects.filter(parent__isnull=True).order_by("slug"):
        topo = topology.build(root)
        runners = {r["id"]: r for r in topo["runners"]}
        for ws in topo["workspaces"]:
            for agent in ws["agents"]:
                found = _reason(agent, runners) or _own_list_unusable(agent, runners)
                if found is None:
                    continue
                title, details, reason = found
                slug = agent["slug"]
                out.append(Raise(
                    subject_key=f"agent:{slug}:routing",
                    workspace=ws["slug"],
                    title=title,
                    body="Messages to it will wait until it has a computer it can use. Choose one on its Settings page.",
                    details=details,
                    url=settings_path(ws["slug"], slug),
                    scopes=(f"agent:{slug}", f"workspace:{ws['slug']}"),
                    fingerprint=hashlib.sha256(reason.encode()).hexdigest(),
                ))
    return out


def _agent_of(alert):
    parts = alert.subject_key.split(":")
    if len(parts) != 3 or parts[0] != "agent" or parts[2] != "routing":
        return None
    return Agent.objects.filter(slug=parts[1], workspace_id=alert.workspace_id).first()


def default_person(alert):
    agent = _agent_of(alert)
    return agent.owner if agent is not None else None


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    agent = _agent_of(alert)
    if agent is None or not perms.can(user, agent.workspace_id, perms.AGENT_WORK):
        return []
    return [Action("routing", "Choose its computer", True, href=settings_path(agent.workspace_id, agent.slug)),
            DISMISS]


def perform(alert, user, action_id) -> None:
    # `routing` is a link and `dismiss` is the framework's: nothing runs here.
    raise ValueError(f"agent_cant_run has no handler for {action_id!r}")
