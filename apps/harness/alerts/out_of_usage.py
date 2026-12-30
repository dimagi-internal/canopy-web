"""Alert source `agents_out_of_usage`: agents nothing can run until a computer's Claude usage limit resets.

A computer whose Claude logins all reach their usage cap pauses itself until the reset
(`runner hooks.pause_for_usage_limit`, `cloud_runner._park_until_cap_resets`). For an agent with another
computer that is up, that is nothing. For one with none it is an outage, and each thing that could have
said so left it to another: a paused computer is a fact on its own page, the notice of the cap names no
agent, an agent's routing is as set up as before, and a stuck message is told only to whoever sent one.

One alert per computer, for the agents of one organisation: the capped computer that starts again first,
naming every agent that waits for it, how many requests wait, and when it is back. It closes by itself when
the computer is back or the agent gets another one that is up.

Only a pause at the cap with a reset the box could read. Not a person's own pause, nor an agent or the
fleet on hold (somebody decided it); not an account out of credit (`runner_credential` says that); not a
box that is merely offline (liveness raises nothing, and nobody could say when it is back); and not a cap
whose reset was unreadable: such a box tries again every half hour, and each try would be a new alert.

Who is told: whoever administers that computer (`can_administer_runner`), as for its other alerts.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime

from django.db.models import Q

from apps.agents.models import Agent
from apps.attention.alerts import DISMISS, Action, Raise
from apps.workspaces.models import Workspace

from .. import clis, machine_names, topology
from ..claim_reach import runner_situation
from ..models import FleetHold, Runner, Turn
from ..runners import LAPTOP_CAP_PAUSE_PREFIX, can_administer_runner
from .runner_credential import runner_path

KIND = "agents_out_of_usage"
SEVERITY = "blocking"
HANDLER = "people"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("open", "dismiss")

#: How both runners word the pause they set at the cap (a cloud box puts its own mark in front), and what
#: they add when the CLI named no reset they could read.
_CAPPED, _GUESSED = LAPTOP_CAP_PAUSE_PREFIX, "reset unreadable"
#: Agents the title names; the rest are counted, and `details` lists them all.
NAMED = 3


def capped(runner) -> bool:
    """`runner` paused itself at its Claude usage cap, until a reset it read."""
    note = runner.paused_note or ""
    return (runner.paused and runner.unpause_at is not None and note.removeprefix("[box] ").startswith(_CAPPED)
            and _GUESSED not in note)


def _up(runner) -> bool:
    """It takes work now, or is a shared machine that starts when there is some."""
    return runner.wakeable or (runner.live_status in (Runner.ONLINE, Runner.DEGRADED)
                               and any(cli.signed_in for cli in clis.reported(runner).values()))


def _when(at: datetime) -> str:
    return f"{at:%H:%M} UTC on {at:%a %d %b}"


def _names(names: list[str]) -> str:
    more = len(names) - NAMED
    shown = names[:NAMED] + ([f"{more} more"] if more > 0 else [])
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"


def _waiting(slugs) -> int:
    return Turn.objects.filter(Q(agent__slug__in=slugs) | Q(chat_session__agent__slug__in=slugs),
                               status=Turn.QUEUED).count()


def _raise(root: Workspace, runner, agents: list[tuple[dict, list]]) -> Raise:
    agents = sorted(agents, key=lambda pair: pair[0]["name"])
    slugs = [agent["slug"] for agent, _boxes in agents]
    who, computer, back = _names([a["name"] for a, _boxes in agents]), machine_names.display_name(runner), _when(runner.unpause_at)
    n = _waiting(slugs)
    waiting = f" {n} request{'s wait' if n != 1 else ' waits'} until then." if n else ""
    return Raise(
        subject_key=f"runner:{runner.pk}:usage:{root.slug}", workspace=root.slug, url=runner_path(runner),
        title=f"{who} cannot work until {back}: no computer can run {'it' if len(agents) == 1 else 'them'}",
        body=(f"{computer} reached its Claude usage limit and paused itself, and no other computer that may run "
              f"{who} is on. It starts again by itself at {back}.{waiting} To go on sooner, turn on another computer "
              f"or choose one on the agent's Settings page, or give {computer} a Claude account with usage left."),
        details="\n".join(f"{agent['name']} ({agent['slug']}): {'; '.join(runner_situation(b) for b in boxes)}"
                          for agent, boxes in agents),
        scopes=(f"runner:{runner.pk}", f"workspace:{root.slug}", *[f"agent:{slug}" for slug in slugs]),
        fingerprint=runner.unpause_at.isoformat(),
    )


def reconcile(now) -> list[Raise]:
    # Nearly always nothing is capped, and then nothing more is read.
    if (not any(map(capped, Runner.objects.filter(paused=True, unpause_at__isnull=False).exclude(status=Runner.RETIRED)))
            or FleetHold.is_held()):
        return []
    out: list[Raise] = []
    held = set(Agent.objects.filter(held=True).values_list("slug", flat=True))
    for root in Workspace.objects.filter(parent__isnull=True).order_by("slug"):
        agents = [a for ws in topology.build(root)["workspaces"] for a in ws["agents"] if a["slug"] not in held]
        boxes = (Runner.objects.select_related("owner", "paused_by", "fleet", "fleet_tree")
                 .in_bulk({r["runner_id"] for a in agents for r in a["routes"]}))
        waiting_for = defaultdict(list)
        for agent in agents:
            may_use = list({r["runner_id"]: boxes[r["runner_id"]] for r in agent["routes"]
                            if r["enabled"] and r["can_claim"]}.values())
            resting = [r for r in may_use if capped(r)]
            if resting and not any(map(_up, may_use)):
                waiting_for[min(resting, key=lambda r: (r.unpause_at, str(r.pk))).pk].append((agent, may_use))
        out += [_raise(root, boxes[pk], waiting) for pk, waiting in waiting_for.items()]
    return out


def _runner_of(alert):
    parts = alert.subject_key.split(":")
    if len(parts) != 4 or parts[0] != "runner" or parts[2] != "usage":
        return None
    try:
        return Runner.objects.filter(pk=uuid.UUID(parts[1])).select_related("owner").first()
    except ValueError:
        return None


def actions(alert, user) -> list[Action]:
    runner = _runner_of(alert)
    if runner is None or not can_administer_runner(user, runner):
        return []
    return [Action("open", "Open that computer", True, href=runner_path(runner)), DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")
