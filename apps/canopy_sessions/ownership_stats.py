"""Lineage stats: counts by owning agent, for the improvement loop (`GET /lineage-stats`)."""
from __future__ import annotations

from apps.agents.models import Agent
from apps.harness.session_ownership import ASKABLE, OWN

from .models import Session, SessionOwnershipEvent
from .ownership import NEEDS_JUDGMENT, SPAWN_CAP, SYS_SETTLE
from .reaper import orphans, stale_handoffs


def stats(workspace_slugs: set[str], *, since) -> list[dict]:
    """Counts by owning agent, over `workspace_slugs`, for the improvement loop."""

    E = SessionOwnershipEvent
    rows: dict[str, dict] = {}

    def row(slug: str) -> dict:
        return rows.setdefault(slug or "", {
            "agent_slug": slug or "", "dispatched_managed": 0, "dispatched_handoff": 0,
            "closed_by_parent": 0, "orphaned": 0, "reaped": 0, "needs_judgment": 0,
            "handoffs_open_stale": 0, "take_overs": 0, "spawn_cap_refusals": 0,
            "ownership_refusals": 0, "settled": 0, "settle_handoffs": 0, "nudges": 0})

    events = E.objects.filter(workspace_id__in=workspace_slugs, at__gte=since)
    logins = dict(Agent.objects.filter(user__isnull=False).values_list("user_id", "slug"))
    # Work canopy started (`own`) was dispatched by nobody, and closing it is no parent's act.
    events = events.exclude(kind__in=(E.CREATED, E.CLOSED), to_ownership=OWN)
    for e in events.only("kind", "agent_slug", "to_ownership", "actor_id", "code", "system"):
        r = row(e.agent_slug)
        if e.kind == E.CREATED:
            if e.to_ownership in ASKABLE:
                r[f"dispatched_{e.to_ownership}"] += 1
        elif e.kind == E.CLOSED and e.agent_slug and logins.get(e.actor_id) == e.agent_slug:
            r["closed_by_parent"] += 1
        elif e.kind == E.REAPED:
            r["reaped"] += 1
        elif e.kind == E.SETTLED:
            r["settled"] += 1
        elif e.kind == E.HAND_OFF and e.system == SYS_SETTLE:
            r["settle_handoffs"] += 1
        elif e.kind == E.NUDGED:
            r["nudges"] += 1
        elif e.kind == E.TAKE_OVER:
            r["take_overs"] += 1
        elif e.kind == E.REFUSED:
            r["spawn_cap_refusals" if e.code == SPAWN_CAP else "ownership_refusals"] += 1
    live = Session.objects.filter(workspace_id__in=workspace_slugs)
    for slug in orphans(live).values_list("owner_agent__slug", flat=True):
        row(slug)["orphaned"] += 1
    for slug in (live.filter(reap_state=NEEDS_JUDGMENT).exclude(status=Session.ARCHIVED)
                 .values_list("owner_agent__slug", flat=True)):
        row(slug)["needs_judgment"] += 1
    for slug in stale_handoffs(live).values_list("owner_agent__slug", flat=True):
        row(slug)["handoffs_open_stale"] += 1
    return sorted(rows.values(), key=lambda r: r["agent_slug"])
