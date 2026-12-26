"""Alert source `vault_read_anomaly`: a read of an agent's secrets that Canopy watches
for — a box reading outside a turn (`no-turn`, or `no-turn-check` when it says it is a
verification run), a burst of reads (`burst`), or a read refused for a bad or missing
device proof (`device-proof`). What each one means is `vault_alerts._WHY`.

ONE alert per (agent, anomaly kind). The vault path records every read it flags as an
`AgentCredentialAlert` row (shown beside the credential read history, one per kind,
agent and runner per hour) and raises this alert at once (`vault_alerts.raise_alert`);
it sends no email of its own (`vault_alerts.UNIFIED`). A repeat updates the open alert
— its count, its newest detail — and tells no one again.

The exception is a refused request on a PERSON's own login: one alert per (agent, person), asked of
that person on its own page (`credentials/refused_login.py`: the two answers, when the owner is
asked instead, and what closes by itself).

Who is told of the rest: the agent's OWNER, by the hand-off (`handler_user`), as the vault email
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

from apps.attention.alerts import DISMISS, Action, Inform, Raise, inform, page_path
from apps.attention.models import Alert, AlertEvent
from apps.workspaces import links as wslinks

from .credentials import refused_login, vault_alerts
from .models import Agent, AgentCredentialAlert

KIND = "vault_read_anomaly"
SEVERITY = "blocking"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("pause_runner", "hold_agent", "dismiss", refused_login.WAS_ME, refused_login.NOT_ME)
#: The `AgentCredentialAlert.kind`s this source tells.
ANOMALIES = (AgentCredentialAlert.NO_TURN, AgentCredentialAlert.NO_TURN_CHECK,
             AgentCredentialAlert.BURST, AgentCredentialAlert.DEVICE_PROOF)
#: How far back a flagged read still counts. Past it, an alert nobody acted on resolves.
RECENT = dt.timedelta(days=7)


def subject_key(agent_pk: int, anomaly: str, person: int | None = None) -> str:
    return f"vault_read:{agent_pk}:{anomaly}" + (f":{person}" if person else "")


def _key(row) -> str:
    return subject_key(row.agent_id, row.kind, refused_login.person_asked(row))


def _parse(alert) -> tuple[int, str, int | None] | None:
    head, pk, anomaly, person = (alert.subject_key.split(":") + [""] * 3)[:4]
    if head != "vault_read" or anomaly not in ANOMALIES or not pk.isdecimal():
        return None
    return int(pk), anomaly, int(person) if person.isdecimal() else None


def _rows(now, *, agent_ids=None, anomaly=None):
    # Only rows the vault path handed to this alert: one it already emailed itself
    # (before this source existed) must not be told a second time.
    qs = (AgentCredentialAlert.objects.filter(kind__in=ANOMALIES, last_seen_at__gte=now - RECENT,
                                              notified__unified=KIND)
          .select_related("agent", "runner", "user").order_by("-last_seen_at"))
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


def asks(alert) -> bool:
    """Is it the question for a person whose login was used? It is answered on its own page."""
    parsed = _parse(alert)
    return parsed is not None and parsed[2] is not None


def _settled(keys) -> dict[str, dt.datetime]:
    """subject_key -> when it was last closed, open again or not: a question already answered is
    not part of the next one, or "Not me" would cancel a login they had vouched for."""
    return dict(AlertEvent.objects.filter(alert__kind=KIND, alert__subject_key__in=list(keys),
                                          kind=AlertEvent.RESOLVED)
                .order_by("at").values_list("alert__subject_key", "at"))


def _answered(keys) -> dict[str, dt.datetime]:
    """subject_key -> when its person last said "That was me", while that answer still holds."""
    since = timezone.now() - refused_login.ANSWER_HOLDS
    return dict(AlertEvent.objects.filter(alert__kind=KIND, alert__subject_key__in=list(keys), kind=AlertEvent.ACTED,
                                          action_id=refused_login.WAS_ME, at__gte=since)
                .order_by("at").values_list("alert__subject_key", "at"))


def _asked_since(key: str) -> dt.datetime | None:
    """When the open question `key` was last put to its person."""
    return (AlertEvent.objects.filter(alert__kind=KIND, alert__subject_key=key, alert__status=Alert.OPEN,
                                      kind__in=(AlertEvent.RAISED, AlertEvent.REOPENED))
            .order_by("-at").values_list("at", flat=True).first())


def _title(agent, anomaly: str) -> str:
    name = agent.display_name or agent.slug
    return {
        AgentCredentialAlert.NO_TURN: f"{name}'s saved logins were opened while it was not working",
        AgentCredentialAlert.NO_TURN_CHECK: f"Was someone checking {name}'s saved logins?",
        AgentCredentialAlert.BURST: f"{name}'s saved logins were opened unusually often",
        AgentCredentialAlert.DEVICE_PROOF: f"Canopy blocked a request for {name}'s saved logins",
    }[anomaly]


def _details(rows) -> str:
    newest = rows[0]
    count = sum(r.occurrences for r in rows)
    boxes = sorted({r.runner.name for r in rows if r.runner_id})
    lines = [newest.detail, *vault_alerts.context_lines(newest.context or {})]
    why = vault_alerts.why(newest)
    if why:
        lines.append(why)
    seen = f"Seen {count} time{'s' if count != 1 else ''} since {rows[-1].created_at:%Y-%m-%d %H:%M} UTC"
    lines.append(seen + (f", on {', '.join(boxes)}." if boxes else "."))
    return "\n".join(lines)


def _ask(agent, rows, now) -> Raise:
    """The question for the person whose login `rows` came on; the owner's, once it has waited too long."""
    newest = rows[0]
    person, name = newest.user, agent.display_name or agent.slug
    key = _key(newest)
    owner = agent.owner if agent.owner_id and agent.owner.is_active else None
    asked = _asked_since(key)
    waited = asked is not None and now - asked > refused_login.ANSWER_WITHIN
    to_owner = (waited or not person.is_active) and owner != person
    informs = ()
    if owner is not None and owner != person and not to_owner:
        head, text = refused_login.owner_notice(newest, name, person.email)
        informs = (Inform(owner.pk, f"asked:{rows[-1].pk}", head, text, "", quiet=True),)
    return Raise(
        subject_key=key,
        workspace=agent.workspace_id,
        title=refused_login.owner_title(name, person.email) if to_owner else refused_login.title(name),
        body=(refused_login.owner_body(newest, name, person.email) if to_owner
              else refused_login.body(newest, name)),
        details=f"{_details(rows)}\n\n{refused_login.details_for(newest, name)}",
        url=wslinks.scoped_path(agent.workspace_id,
                                f"/agents/{agent.slug}/settings/security#{vault_alerts.anchor(newest.kind)}"),
        scopes=(f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"),
        # A request they have not been asked about is news, even after an admin dismissed the last one.
        fingerprint="ask:" + ";".join(sorted({"|".join(map(str, refused_login.same_request(r))) for r in rows})),
        handler_user=(owner.pk if owner else None) if to_owner else person.pk,
        inform=informs,
    )


def raise_for(agent, anomaly: str, rows, now=None) -> Raise | None:
    """The alert `agent`'s `anomaly` needs, from its flagged reads `rows` (newest first)."""
    if not rows:
        return None
    if refused_login.person_asked(rows[0]):
        return _ask(agent, rows, now or timezone.now())
    newest = rows[0]
    anchor = vault_alerts.anchor(anomaly)
    url = wslinks.scoped_path(agent.workspace_id, f"/agents/{agent.slug}/settings/security#{anchor}")
    runners = sorted({str(r.runner_id) for r in rows if r.runner_id})
    owner = agent.owner_id if agent.owner_id and agent.owner.is_active else None
    return Raise(
        subject_key=subject_key(agent.pk, anomaly),
        workspace=agent.workspace_id,
        title=_title(agent, anomaly),
        url=url,
        scopes=(f"agent:{agent.slug}", f"workspace:{agent.workspace_id}", *[f"runner:{r}" for r in runners]),
        body=vault_alerts.what_to_do(newest),
        details=_details(rows),
        # Which boxes did it: a repeat by the same boxes is the same problem (a dismiss
        # sticks); a box not seen before is news.
        fingerprint=f"{anomaly}:{','.join(runners) or 'no-box'}",
        handler_user=owner,
    )


def _group(rows) -> dict[str, list]:
    """The rows that still need someone, by the alert they belong to."""
    keys = {_key(r) for r in rows}
    questions = {_key(r) for r in rows if refused_login.person_asked(r)}
    closed = {**_closed_since(keys - questions), **_settled(questions)}
    answered = _answered(questions)
    vouched = {(_key(r), refused_login.same_request(r)) for r in rows
               if (at := answered.get(_key(r))) is not None and r.created_at <= at}
    out: dict[str, list] = {}
    for row in rows:
        key = _key(row)
        if refused_login.nothing_to_do((row.context or {}).get(refused_login.FACTS)):
            continue  # the rule changed since it was recorded: nobody is asked about it any more
        if (since := closed.get(key)) is not None and row.last_seen_at <= since:
            continue
        if (key, refused_login.same_request(row)) in vouched:
            continue
        out.setdefault(key, []).append(row)
    return out


def reconcile(now) -> list[Raise]:
    out = []
    for group in _group(list(_rows(now))).values():
        r = raise_for(group[0].agent, group[0].kind, group, now)
        if r is not None:
            out.append(r)
    return out


def raise_one(agent, anomaly: str, person: int | None = None, now=None) -> Raise | None:
    """This (agent, anomaly, person asked)'s alert as it stands now — for the vault path's `raise_now`."""
    now = now or timezone.now()
    rows = list(_rows(now, agent_ids=[agent.pk], anomaly=anomaly))
    return raise_for(agent, anomaly, _group(rows).get(subject_key(agent.pk, anomaly, person), []), now)


def _newest_runner(agent, anomaly):
    """The box the alert is about: its newest read's. None when that read named no box, never
    a box from an older alert, or "Pause" would stop a machine that did nothing."""
    rows = _rows(timezone.now(), agent_ids=[agent.pk], anomaly=anomaly)
    return next((row.runner for row in rows if not refused_login.person_asked(row)), None)


def _subject(alert):
    parsed = _parse(alert)
    if parsed is None:
        return None, None, None
    agent = Agent.objects.filter(pk=parsed[0]).select_related("owner").first()
    return agent, parsed[1], parsed[2]


def actions(alert, user) -> list[Action]:
    from apps.harness.runners import can_administer_runner  # noqa: PLC0415 — agents→harness only here

    if not getattr(user, "is_authenticated", False):
        return []
    agent, anomaly, person = _subject(alert)
    if agent is None:
        return []
    if person == user.pk:
        # Never Dismiss, whatever else they administer: it would let whoever holds their login
        # clear the warning without the passkey.
        return [Action(refused_login.WAS_ME, "That was me", True, passkey=True),
                Action(refused_login.NOT_ME, "Not me, cancel this login", True)]
    out: list[Action] = []
    runner = _newest_runner(agent, anomaly) if person is None else None
    if runner is not None and not runner.paused and can_administer_runner(user, runner):
        out.append(Action("pause_runner", f"Pause {runner.name}", True))
    if agent.is_admin(user):
        if not agent.held:
            out.append(Action("hold_agent", f"Put {agent.display_name or agent.slug} on hold", True))
        out.append(DISMISS)
    return out


def _not_me(alert, user, agent, anomaly) -> None:
    rows = _group(list(_rows(timezone.now(), agent_ids=[agent.pk], anomaly=anomaly))).get(alert.subject_key, [])
    cancelled = refused_login.cancel_logins(rows)
    if agent.owner_id and agent.owner_id != user.pk:
        head, text = refused_login.cancelled_notice(agent.display_name or agent.slug, user.email, bool(cancelled))
        inform(alert, (Inform(agent.owner_id, f"not_me:{timezone.now().isoformat()}", head, text,
                              page_path(alert), quiet=True),))


def perform(alert, user, action_id) -> None:
    from apps.harness import services as harness  # noqa: PLC0415 — agents→harness only here

    agent, anomaly, person = _subject(alert)
    if agent is None:
        raise ValueError("the agent is gone")
    if action_id == refused_login.WAS_ME:
        return  # their answer is the `acted` event `_answered` reads
    if action_id == refused_login.NOT_ME:
        _not_me(alert, user, agent, anomaly)
        return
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
