"""A fleet machine whose disk is nearly full: shown as such, and passed over for new work while
another machine of its fleet can really take that very work now.

Only a preference between interchangeable machines (`routing_orders._peers`), never a hold of its own:
in any doubt about the other machine the nearly full one is used, as if its disk were empty. The claim
asks it inside the ten seconds one machine leaves a turn to another anyway (`routing_orders._held_for`),
and `placement.fleet_member_for` for a chat started "on the fleet" (`first_for`). The free share is the runner's own `disk`
check in its last heartbeat, so nobody reads the database to know it. Below about 2 GB free the box
itself stops claiming (`cloud_runner.claim_gate`), which is `capacity.full`'s matter.
"""
from __future__ import annotations

import logging
import re

from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from . import capacity, clis, isolation, mail_reading
from .models import Runner, Turn

logger = logging.getLogger(__name__)

#: Nearly full: less than this share of its disk is free.
LOW_DISK = 0.10
#: What the `disk` check says (`cloud_runner._disk_check`): "... of 145.0 GiB, 9.3 GiB free".
_FREE = re.compile(r" of ([\d.]+) GiB, ([\d.]+) GiB free")
#: How long the agents a box said it is not taking now are believed. It asks at least once a minute.
_REFUSED_FOR_S = 90


def free_share(runner: Runner) -> float | None:
    """The share of its disk that is free, as its last heartbeat said; None when it did not. Never raises."""
    try:
        for check in (runner.health or {}).get("checks") or []:
            if check.get("name") == "disk" and (m := _FREE.search(check.get("detail") or "")):
                return float(m.group(2)) / float(m.group(1))
    except (AttributeError, TypeError, ValueError, ZeroDivisionError):
        pass  # a box's own words, read inside the claim: what makes no sense says nothing
    return None


def low(runner: Runner) -> bool:
    """A fleet machine whose disk is nearly full."""
    share = free_share(runner) if runner.fleet_id is not None else None
    return share is not None and share < LOW_DISK


# -- which agents a box is not taking just now -------------------------------------
def _refused_key(runner: Runner) -> str:
    return f"harness:claim-refused:{runner.pk}"


def note_refused(runner: Runner, slugs) -> None:
    """Remember the agents this box asked not to be given (it is preparing one, or cannot read
    its credentials for now). Never raises: it is asked inside the claim."""
    try:
        cache.set(_refused_key(runner), list(slugs), _REFUSED_FOR_S)
    except Exception:  # noqa: BLE001 — see above
        logger.exception("could not note what runner %s refuses", runner.pk)


def _refuses(runner: Runner, agent) -> bool:
    if agent is None:
        return False
    if not hasattr(runner, "_claim_refused"):
        try:
            runner._claim_refused = set(cache.get(_refused_key(runner)) or ())
        except Exception:  # noqa: BLE001 — in doubt, it refuses: the nearly full one takes the work
            logger.exception("could not read what runner %s refuses", runner.pk)
            return True
    return agent.slug in runner._claim_refused


# -- can another machine take it? --------------------------------------------------
def _ready(other: Runner, than: Runner, agent) -> bool:
    """Whether `other` is taking work of `agent` now, by everything canopy knows of it."""
    from .fleet_replacements import behind  # noqa: PLC0415 — fleet_replacements reaches the fleet stack
    from .routing_orders import cannot_serve  # noqa: PLC0415 — routing_orders asks this module

    share, polled = free_share(other), other.last_claim_poll_at
    if (share is None or share < LOW_DISK or not other.is_available or other.setting_up
            or polled is None or timezone.now() - polled > capacity.FRESH):
        return False
    if behind(other) and not behind(than):
        return False
    room = capacity.room_of(other)
    return (room.has_memory and room.claiming and not room.starved
            and not cannot_serve(other, agent) and not _refuses(other, agent))


def gives_way(runner: Runner, other: Runner, turn: Turn) -> bool:
    """Whether `runner`, nearly out of disk, leaves `turn` to `other`, a machine that could be given
    it too (its peer, in the same list). A job is never left: a machine runs one at a time."""
    from .routing_machine import turn_serves_refusal  # noqa: PLC0415 — the routing stack asks this module
    from .routing_orders import is_job_gated  # noqa: PLC0415 — as above

    return (low(runner) and not is_job_gated(turn) and not getattr(turn, "_rides_here", False)
            and _ready(other, runner, turn.acting_agent)
            and (not turn.chat_session_id or other.session_capable())
            and clis.choose(turn, other) is not None
            and not turn_serves_refusal(other, turn) and mail_reading.refusal(other, turn) is None
            and (isolation.runner_isolates(other) or isolation.refusal(other, turn) is None))


def unlisted_peers(runner: Runner, turn: Turn, project: str, workspace_id) -> list[Runner]:
    """The other machines that could be given repo work no runner order routes, [] unless `runner`'s
    disk is nearly full (so a healthy machine's claim asks nothing). Read once per claim."""
    from . import runner_requirements as rr  # noqa: PLC0415 — as routing_orders
    from .routing_machine import prime_machine_runners  # noqa: PLC0415 — as above

    if not low(runner):
        return []
    peers = getattr(runner, "_low_disk_peers", None)
    if peers is None:
        peers = list(Runner.objects.filter(
            fleet_id=runner.fleet_id, fleet_tree_id=runner.fleet_tree_id, owner_id=runner.owner_id,
            workspace_id=runner.workspace_id, power=Runner.POWER_ON, leave__isnull=True)
            .exclude(status=Runner.RETIRED).exclude(pk=runner.pk).order_by("name")
            .select_related("owner").prefetch_related("declared_flags"))
        prime_machine_runners(peers)
        capacity.prime(peers)
        for p in peers:  # one owner: what the opt-in says, and the workspace tree, is read once
            setattr(p, Runner.OPT_IN_CACHE, runner._opt_in())
            p.__dict__["_workspace_ancestors"] = runner.__dict__.setdefault("_workspace_ancestors", {})
        runner._low_disk_peers = peers
    needs = rr.requirements_of(turn)
    return [p for p in peers if not p.directed_only() and rr.runner_satisfies(p, needs)
            and (not project or p.offers_project_in(project, workspace_id))]


def first_for(ranked: list[Runner], session) -> Runner:
    """The machine for a chat being started: the first of `ranked` (best first), or when its disk is nearly
    full, the next that could run the chat now. Only for one chat at a time: whatever moves many in one pass
    spreads them by its own count, which this knows nothing of."""
    from .routing_machine import prime_machine_runners  # noqa: PLC0415 — the routing stack asks this module
    from .routing_orders import _peers  # noqa: PLC0415 — as above

    first = ranked[0]
    if not low(first):
        return first
    prime_machine_runners(ranked)
    capacity.prime(ranked)
    agent = session.agent if session.agent_id else None
    wants = [session.cli] if session.cli else clis.offered(agent)

    def able(other: Runner) -> bool:
        has, room = clis.reported(other), capacity.room_of(other)
        # A chat stays where it is put, and one whose first message is not sent yet is in no count. So only a
        # machine with a processor to spare and nothing waiting for it: near its cap, a burst would pass it.
        return (room.turns < room.cpus and _peers(other, first) and _ready(other, first, agent)
                and any(c in has and has[c].signed_in for c in wants)
                and not Turn.objects.filter(Q(pinned_runner=other) | Q(chat_session__runner_binding__runner=other),
                                            status=Turn.QUEUED).exists())

    return next((r for r in ranked[1:] if able(r)), first)
