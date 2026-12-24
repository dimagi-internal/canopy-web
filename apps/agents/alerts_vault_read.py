"""Alert source `vault_read_anomaly`: a read of an agent's secrets that Canopy watches
for — a box reading outside a turn (`no-turn`, or `no-turn-check` when it says it is a
verification run), a burst of reads (`burst`), or a read refused for a bad or missing
device proof (`device-proof`). What each one means is `vault_alerts._WHY`.

ONE alert per (agent, anomaly kind). The vault path records every read it flags as an
`AgentCredentialAlert` row (shown beside the credential read history, one per kind,
agent and runner per hour) and raises this alert at once (`vault_alerts.raise_alert`);
it sends no email of its own (`vault_alerts.UNIFIED`). A repeat updates the open alert
— its count, its newest detail — and tells no one again.

Who is told: the agent's OWNER, by the hand-off (`handler_user`), as the vault email
used to. An agent with no owner is a blocking alert, told to whoever holds a closing
action on it (its admins).

The fixes, what the anomaly email told the person to do:

* `pause_runner` — "Pause <box>": stop the box that did it from taking any work
  (`harness.services.pause`; reversible on the runner's page). Offered when the newest
  read names a box and the viewer may administer it.
* `hold_agent` — "Put <agent> on hold": no runner starts the agent's turns until it is
  released (the per-agent hold). Offered to the agent's admins.
* `dismiss` — it was expected (someone was checking, a known box). Sticks while the same
  boxes keep doing it; a box not seen before reopens it.

Both handlers close it. A read AFTER the close is a new incident: the alert reopens
and its person is told again. Rows older than `RECENT` stop counting, so an alert nobody
touched resolves itself once the reads stop.
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.attention.alerts import DISMISS, Action, Raise
from apps.attention.models import Alert
from apps.workspaces import links as wslinks

from .credentials import vault_alerts
from .models import Agent, AgentCredentialAlert

KIND = "vault_read_anomaly"
SEVERITY = "blocking"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("pause_runner", "hold_agent", "dismiss")
#: The `AgentCredentialAlert.kind`s this source tells.
ANOMALIES = (AgentCredentialAlert.NO_TURN, AgentCredentialAlert.NO_TURN_CHECK,
             AgentCredentialAlert.BURST, AgentCredentialAlert.DEVICE_PROOF)
#: How far back a flagged read still counts. Past it, an alert nobody acted on resolves.
RECENT = dt.timedelta(days=7)


def subject_key(agent_pk: int, anomaly: str) -> str:
    return f"vault_read:{agent_pk}:{anomaly}"


def _parse(alert) -> tuple[int, str] | None:
    head, _, rest = alert.subject_key.partition(":")
    pk, _, anomaly = rest.partition(":")
    if head != "vault_read" or anomaly not in ANOMALIES or not pk.isdecimal():
        return None
    return int(pk), anomaly


def _rows(now, *, agent_ids=None, anomaly=None):
    # Only rows the vault path handed to this alert: one it already emailed itself
    # (before this source existed) must not be told a second time.
    qs = (AgentCredentialAlert.objects.filter(kind__in=ANOMALIES, last_seen_at__gte=now - RECENT,
                                              notified__unified=KIND)
          .select_related("agent", "runner").order_by("-last_seen_at"))
    if agent_ids is not None:
        qs = qs.filter(agent_id__in=list(agent_ids))
    if anomaly is not None:
        qs = qs.filter(kind=anomaly)
    return qs


def _closed_since(keys) -> dict[str, dt.datetime]:
    """subject_key -> when it was RESOLVED, for those that were. Only reads after that
    count again: a resolved alert stays resolved until a new read reopens it."""
    return dict(Alert.objects.filter(kind=KIND, subject_key__in=list(keys), status=Alert.RESOLVED,
                                     closed_at__isnull=False).values_list("subject_key", "closed_at"))


def _title(agent, anomaly: str, runner) -> str:
    name = agent.display_name or agent.slug
    box = runner.name if runner is not None else "A box"
    return {
        AgentCredentialAlert.NO_TURN: f"{box} read {name}'s secrets outside a turn",
        AgentCredentialAlert.NO_TURN_CHECK: f"{box} read {name}'s secrets outside a turn (labelled a check)",
        AgentCredentialAlert.BURST: f"Burst of reads of {name}'s secrets",
        AgentCredentialAlert.DEVICE_PROOF: f"A request for {name}'s secrets from an unproven machine was refused",
    }[anomaly]


def _body(rows) -> str:
    newest = rows[0]
    count = sum(r.occurrences for r in rows)
    boxes = sorted({r.runner.name for r in rows if r.runner_id})
    # What to do comes first: it is read on a phone, by someone who did not cause it.
    lines = [vault_alerts.what_to_do(newest), newest.detail]
    lines += vault_alerts.context_lines(newest.context or {})
    why = vault_alerts.why(newest)
    if why:
        lines.append(why)
    seen = f"Seen {count} time{'s' if count != 1 else ''} since {rows[-1].created_at:%Y-%m-%d %H:%M} UTC"
    lines.append(seen + (f", on {', '.join(boxes)}." if boxes else "."))
    return "\n\n".join(lines)


def raise_for(agent, anomaly: str, rows) -> Raise | None:
    """The alert `agent`'s `anomaly` needs, from its flagged reads `rows` (newest first)."""
    if not rows:
        return None
    newest = rows[0]
    anchor = vault_alerts.anchor(anomaly)
    url = wslinks.scoped_path(agent.workspace_id, f"/agents/{agent.slug}/settings/security#{anchor}")
    runners = sorted({str(r.runner_id) for r in rows if r.runner_id})
    owner = agent.owner_id if agent.owner_id and agent.owner.is_active else None
    return Raise(
        subject_key=subject_key(agent.pk, anomaly),
        workspace=agent.workspace_id,
        title=_title(agent, anomaly, newest.runner),
        url=url,
        scopes=(f"agent:{agent.slug}", f"workspace:{agent.workspace_id}", *[f"runner:{r}" for r in runners]),
        body=_body(rows),
        # Which boxes did it: a repeat by the same boxes is the same problem (a dismiss
        # sticks); a box not seen before is news.
        fingerprint=f"{anomaly}:{','.join(runners) or 'no-box'}",
        handler_user=owner,
    )


def _group(rows, closed) -> dict[tuple[int, str], list]:
    out: dict[tuple[int, str], list] = {}
    for row in rows:
        since = closed.get(subject_key(row.agent_id, row.kind))
        if since is not None and row.last_seen_at <= since:
            continue
        out.setdefault((row.agent_id, row.kind), []).append(row)
    return out


def reconcile(now) -> list[Raise]:
    rows = list(_rows(now))
    closed = _closed_since({subject_key(r.agent_id, r.kind) for r in rows})
    out = []
    for (_, anomaly), group in _group(rows, closed).items():
        r = raise_for(group[0].agent, anomaly, group)
        if r is not None:
            out.append(r)
    return out


def raise_one(agent, anomaly: str, now=None) -> Raise | None:
    """This (agent, anomaly)'s alert as it stands now — for the vault path's `raise_now`."""
    now = now or timezone.now()
    rows = list(_rows(now, agent_ids=[agent.pk], anomaly=anomaly))
    closed = _closed_since([subject_key(agent.pk, anomaly)])
    return raise_for(agent, anomaly, _group(rows, closed).get((agent.pk, anomaly), []))


def _newest_runner(agent, anomaly):
    """The box the alert is about: its newest read's. None when that read named no box, never
    a box from an older alert, or "Pause" would stop a machine that did nothing."""
    row = _rows(timezone.now(), agent_ids=[agent.pk], anomaly=anomaly).first()
    return row.runner if row is not None else None


def _subject(alert):
    parsed = _parse(alert)
    if parsed is None:
        return None, None
    agent = Agent.objects.filter(pk=parsed[0]).select_related("owner").first()
    return agent, parsed[1]


def actions(alert, user) -> list[Action]:
    from apps.harness.runners import can_administer_runner  # noqa: PLC0415 — agents→harness only here

    if not getattr(user, "is_authenticated", False):
        return []
    agent, anomaly = _subject(alert)
    if agent is None:
        return []
    out: list[Action] = []
    runner = _newest_runner(agent, anomaly)
    if runner is not None and not runner.paused and can_administer_runner(user, runner):
        out.append(Action("pause_runner", f"Pause {runner.name}", True))
    if agent.is_admin(user):
        if not agent.held:
            out.append(Action("hold_agent", f"Put {agent.slug} on hold", True))
        out.append(DISMISS)
    return out


def perform(alert, user, action_id) -> None:
    from apps.harness import services as harness  # noqa: PLC0415 — agents→harness only here

    agent, anomaly = _subject(alert)
    if agent is None:
        raise ValueError("the agent is gone")
    if action_id == "pause_runner":
        runner = _newest_runner(agent, anomaly)
        if runner is None:
            raise ValueError("no box to pause")
        harness.pause(runner, note=f"paused from the vault alert on {agent.slug}", by=user)
    elif action_id == "hold_agent":
        if not agent.held:
            agent.held, agent.held_at, agent.held_by = True, timezone.now(), user
        agent.held_note = "held from a vault read alert"
        agent.save(update_fields=["held", "held_note", "held_at", "held_by", "updated_at"])
    else:
        raise ValueError(f"{KIND} has no handler for {action_id!r}")
