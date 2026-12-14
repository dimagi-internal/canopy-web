"""Named reservations of a `pool`'s slots, and who holds each lease
(docs/architecture/capabilities.md § 6, "Reservations").

A reservation sets slots aside for one standing use for days (a demo's personas):

- an acquire that names no reservation is never handed a reserved slot — it queues
  as if the pool had only its unreserved slots — and naming a reserved slot is
  refused (409) with the reservation's name, reason and expiry;
- an acquire naming the reservation (`reservation`) may take its slots, first, and
  then any unreserved one;
- `holders` (emails), when set, narrows who may act for it; the agent's own login
  always may, through a host site too (which names it by that login's email);
- past `expires_at` it reserves nothing. Setting it again renews it.

A reservation holds no lease: its slots stay free until someone acting for it
checks one out, and the lease is still the one lock on a slot.
"""
from __future__ import annotations

import datetime as dt
import re

from django.utils import timezone

from . import services
from .models import AgentCapability, CapabilityLease, CapabilityReservation

#: A reservation's name: what an acquire passes as `reservation`.
NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,59}$")
#: The longest a reservation runs before it must be set again.
MAX_DAYS = 90
MAX_HOLDERS = 50


def _error(status: int, detail: str):
    return services.CapabilityError(status, detail)


def live(cap: AgentCapability, *, now: dt.datetime | None = None) -> list[CapabilityReservation]:
    """The reservations of `cap` still in force, by name."""
    now = now or timezone.now()
    return list(CapabilityReservation.objects.filter(capability=cap, expires_at__gt=now).order_by("name"))


def reserved_slots(cap: AgentCapability, *, now: dt.datetime | None = None) -> dict[str, CapabilityReservation]:
    """{slot: the reservation in force that holds it}."""
    out: dict[str, CapabilityReservation] = {}
    for r in live(cap, now=now):
        for slot in r.slots or []:
            out.setdefault(slot, r)
    return out


def describe(r: CapabilityReservation) -> str:
    why = f" ({r.reason})" if r.reason else ""
    return f"reservation {r.name!r}{why}, until {r.expires_at.date().isoformat()}"


def may_act_for(r: CapabilityReservation, *, email: str, agent_login: bool) -> bool:
    if agent_login or not r.holders:
        return True
    return (email or "").strip().lower() in {h.lower() for h in r.holders}


def resolve(cap: AgentCapability, name: str | None, *, email: str, agent_login: bool
            ) -> CapabilityReservation | None:
    """The reservation an acquire acts for, checked: 422 when `cap` is not a pool or
    has no such reservation in force, 403 when the caller is not one of its holders."""
    name = (name or "").strip()
    if not name:
        return None
    if cap.kind != "pool":
        raise _error(422, f"{cap.name} is not a pool capability: it has no reservations")
    r = CapabilityReservation.objects.filter(capability=cap, name=name, expires_at__gt=timezone.now()).first()
    if r is None:
        names = ", ".join(x.name for x in live(cap)) or "none"
        raise _error(422, f"{cap.agent.slug}/{cap.name} has no reservation {name!r} in force (in force: {names})")
    if not may_act_for(r, email=email, agent_login=agent_login):
        raise _error(403, f"only {', '.join(r.holders)} (or {cap.agent.slug} itself) may act for "
                          f"reservation {name!r}")
    return r


def check_requested_slot(cap: AgentCapability, slot: str | None, reservation: CapabilityReservation | None) -> None:
    """409 when `slot` is reserved for a reservation the acquire does not act for."""
    if not slot:
        return
    holder = reserved_slots(cap).get(slot)
    if holder is not None and (reservation is None or holder.pk != reservation.pk):
        raise _error(409, f"slot {slot} is held for {describe(holder)}; acquire with "
                          f'"reservation": "{holder.name}" to act for it, or take another slot')


def candidate_slots(declared: list[str], free: list[str], reserved: dict[str, CapabilityReservation],
                    reservation_name: str) -> list[str]:
    """The free slots a lease without a requested slot may be handed, best first: its
    own reservation's slots, then unreserved ones. Never another reservation's."""
    own = [s for s in free if s in reserved and reserved[s].name == reservation_name] if reservation_name else []
    open_ = [s for s in free if s not in reserved]
    return own + open_


# ---- who holds a lease ----------------------------------------------------------------

def holder_of(lease: CapabilityLease) -> str:
    """Who holds a lease, for people and refusals: its label, and the login or site
    that took it."""
    who = (getattr(lease.requested_by, "email", "") or "") if lease.requested_by_id else ""
    if lease.site:
        who = f"{who} via {lease.site}" if who else f"site {lease.site}"
    label = (lease.holder or "").strip()
    if label and who:
        return f"{label} ({who})"
    return label or who or "an unnamed holder"


# ---- writing --------------------------------------------------------------------------

def state(r: CapabilityReservation | None) -> dict | None:
    if r is None:
        return None
    return {"name": r.name, "slots": list(r.slots or []), "reason": r.reason, "holders": list(r.holders or []),
            "expires_at": r.expires_at.isoformat()}


def put(cap: AgentCapability, name: str, *, slots: list[str], reason: str, holders: list[str] | None,
        days: float | None, expires_at: dt.datetime | None, by) -> tuple[CapabilityReservation, dict | None]:
    """Create or replace one reservation. 422 on a bad name, an undeclared slot, a slot
    another reservation in force holds, or an expiry in the past or beyond `MAX_DAYS`."""
    if cap.kind != "pool":
        raise _error(422, f"{cap.name} is not a pool capability: only a pool's slots can be reserved")
    if not NAME.match(name or ""):
        raise _error(422, "a reservation name is 1-60 of a-z, 0-9, '.', '_' or '-', starting with a letter or digit")
    declared = list((cap.manifest or {}).get("slots") or [])
    slots = list(dict.fromkeys(slots or []))
    if not slots:
        raise _error(422, "a reservation needs at least one slot")
    bad = [s for s in slots if s not in declared]
    if bad:
        raise _error(422, f"not one of this pool's slots: {', '.join(bad)} (declared: {', '.join(declared)})")
    now = timezone.now()
    if expires_at is None:
        expires_at = now + dt.timedelta(days=days if days is not None else 14)
    if expires_at <= now:
        raise _error(422, "expires_at must be in the future")
    if expires_at > now + dt.timedelta(days=MAX_DAYS):
        raise _error(422, f"a reservation runs at most {MAX_DAYS} days; set it again to renew")
    holders = [h.strip().lower() for h in (holders or []) if h and h.strip()]
    if len(holders) > MAX_HOLDERS or any("@" not in h for h in holders):
        raise _error(422, f"holders are up to {MAX_HOLDERS} email addresses")
    taken = {s: r for s, r in reserved_slots(cap, now=now).items() if r.name != name}
    clash = [f"{s} ({taken[s].name})" for s in slots if s in taken]
    if clash:
        raise _error(422, f"already reserved: {', '.join(clash)}")
    row = CapabilityReservation.objects.filter(capability=cap, name=name).first()
    before = state(row)
    row = row or CapabilityReservation(capability=cap, name=name)
    row.slots, row.reason, row.holders, row.expires_at = slots, (reason or "")[:300], holders, expires_at
    row.updated_by = by if getattr(by, "is_authenticated", False) else None
    row.save()
    return row, before


def delete(cap: AgentCapability, name: str) -> dict | None:
    row = CapabilityReservation.objects.filter(capability=cap, name=name).first()
    if row is None:
        return None
    before = state(row)
    row.delete()
    return before
