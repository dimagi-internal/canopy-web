"""Read-anomaly alerts on an agent's secrets (Canopy Vault Phase 1b).

When an agent resolves its secrets from canopy-web, `/credentials/resolve` is
the only way to their values, so it is where a misuse shows. Three things are
worth a person's attention. Each is recorded here and told through ONE unified
alert per (agent, kind), `vault_read_anomaly` (`apps/agents/alerts_vault_read.py`):
handed to the agent's OWNER, with Pause the box / Put the agent on hold to close it.
This module sends no email.

* `no-turn` — a read by a BOX (resolve's `via == "runner"`: the caller pairs a
  runner this agent routes to AND the request names that box — a device proof
  or an owned `X-Canopy-Runner`; a bare token names no box and is an admin read)
  that names no `X-Canopy-Turn-Id`. The intent is "not from an owner or admin at a
  browser"; in the code, every resolve caller is already an agent admin (`caller_runs_agent` requires
  it), resolve is bearer-only, and the owner/admin-at-a-browser read is a
  Reveal, which never comes through resolve. So the two non-browser readers
  are a box (should be inside a turn) and an admin resolving by hand for their
  own Claude Code session (`via == "admin"` — expected without a
  turn, and alerting on it would email the owner about themselves hourly).
  A box that names itself AND sends `X-Canopy-Read-Purpose: runner-refresh` is
  its own scheduled credential refresh, also expected without a turn. The owner's
  own token proved by their own laptop's device key is the owner opening a
  session there — an `admin` read, not a box.
* `undeclared-ref` — never raised. Comparing a read against a second list of
  names (`Agent.runtime_secrets`) only repeats what is stored, so it would fire on
  nothing but the writers that skipped that list (the Google mint, a delegated token).
  Old rows still show.
* `burst` — more than CANOPY_VAULT_READ_BURST_LIMIT resolves (default 50) of one
  agent inside a 5-minute window. Counted per resolve request, not per ref: one
  unscoped resolve of ACE hands out 45 refs and is one read.
* `device-proof` — a resolve refused for a bad or missing device proof. NOT a
  good proof from an approved box that does not run the agent: that is routing,
  recorded as an `agent.credentials.refused` event with no alert
  (`unrouted_box_refused`) — nor the caller's OWN machine whose key is
  enrolled and waiting for them to approve it (`pending_key_refused`: only they can
  approve it, and they were already emailed the link), nor the agent's own login
  asking with the login canopy-web issued for one of its own running turns
  (`own_turn_refused`: a turn is kept apart from its machine's key by design, so nobody
  has anything to do).
* `zk-wrap-missing` — an approved machine with no copy of the vault key. Told to
  whoever can end the wait (`zk.wrap_route`): nobody while a keeper is about to grant
  an endorsed machine (`wrap_waiting_for_keeper`, an event), the machine's own person
  when they can Confirm access, and only otherwise the owner.

Rows are debounced to one per kind per agent per runner per hour: a repeat inside
the hour bumps the row's `occurrences` (and `repeats`), and the unified alert's
count follows at its next tick. Every row is an `AgentCredentialAlert`, shown beside
the credential read history, and an `agent.credentials.alert` event.

BEST-EFFORT throughout: nothing here may deny a runner its secrets or turn a
401 into a 500, so every entry point swallows its own failures.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.common.rate_limit import slot
from apps.events import services as events
from apps.workspaces import links as wslinks

from ..models import Agent, AgentCredentialAlert
from . import refused_login

logger = logging.getLogger(__name__)

DEBOUNCE = dt.timedelta(hours=1)
#: Every kind is told through a unified alert (`apps/attention`), never an email of this
#: module's own: kind -> the unified alert's kind. `vault_read_anomaly` is one alert per
#: (agent, kind) (`apps/agents/alerts_vault_read.py`); `vault_key_missing` one per machine.
READ_ANOMALY = "vault_read_anomaly"
UNIFIED = {"zk-wrap-missing": "vault_key_missing", "no-turn": READ_ANOMALY,
           "no-turn-check": READ_ANOMALY, "burst": READ_ANOMALY, "device-proof": READ_ANOMALY}
#: `X-Canopy-Read-Purpose` a box sends when it refreshes an agent's credentials
#: outside a turn (canopy `agent prepare --runner`).
REFRESH_PURPOSE = "runner-refresh"
#: `X-Canopy-Read-Purpose: check: <why> (by <user@host>)` — a verification run
#: (canopy `agent prepare --check`). Alerted on, labelled; never exempt.
CHECK_PREFIX = "check:"
BURST_WINDOW_S = 300


def _burst_limit() -> int:
    return int(getattr(settings, "CANOPY_VAULT_READ_BURST_LIMIT", 50) or 50)


def after_read(agent, request, *, via: str, turn_id: str,
               handed: list[str], runner=None) -> list:
    """Check one SUCCESSFUL resolve. `via` is resolve's principal (`runner` or
    `admin`), `handed` the credential refs whose values went out. Returns the alerts raised (new rows
    only)."""
    raised = []
    try:
        user = request.user
        # A box's own credential refresh (the runner-update timer, bootstrap) runs
        # outside any turn by design and says so. It cannot hide a misuse the turn
        # id would have caught: a turn id is not checked against a live turn either,
        # so this alert only ever catches an honest caller nobody expected.
        # The read is still logged; the other checks still run.
        purpose = request.META.get("HTTP_X_CANOPY_READ_PURPOSE", "")
        refresh = runner is not None and purpose == REFRESH_PURPOSE
        if not turn_id and via == "runner" and not refresh:
            box = f" on {runner.name}" if runner is not None else ""
            # A person's or agent's verification run (`canopy agent prepare --check`)
            # says so. It is NOT exempt — anyone holding the token can send the
            # header — it is only worded as the check it claims to be, under its own
            # kind so it never uses up the hour's alert for an unlabelled read.
            check = purpose[len(CHECK_PREFIX):].strip() if purpose.startswith(CHECK_PREFIX) else ""
            if check:
                raised.append(raise_alert(
                    agent, "no-turn-check", user=user, runner=runner, refs=sorted(handed),
                    request=request,
                    detail=f"a box{box} ({_who(user)}) read {agent.slug}'s secrets outside a turn, "
                           f"labelled as a verification check: {' '.join(check.split())[:200]}"))
            else:
                raised.append(raise_alert(
                    agent, "no-turn", user=user, runner=runner, request=request,
                    detail=f"a box{box} ({_who(user)}) read {agent.slug}'s secrets outside a turn "
                           "(no X-Canopy-Turn-Id)",
                    refs=sorted(handed)))
        count = _count_read(agent)
        if count > _burst_limit():
            raised.append(raise_alert(
                agent, "burst", user=user, runner=runner, turn_id=turn_id, request=request,
                detail=f"{count} reads of {agent.slug}'s secrets in under 5 minutes "
                       f"(limit {_burst_limit()})"))
    except Exception:  # noqa: BLE001 - an alert hiccup must not deny a runner its secrets
        logger.exception("vault read-anomaly check failed for %s", agent.slug)
    return [a for a in raised if a is not None]


def device_proof_refused(agent, request, *, reason: str, runner=None):
    """A resolve answered 401 `device_proof_required`.

    The detail says WHO sent it in words an owner can act on. A runner token signs in
    as the runner's owner, so "resolve by <owner>" read as something the owner had done
    and "resolve" as "resolved" (an owner reading "resolved by <owner>" took no action)."""
    try:
        turn = _own_running_turn(agent, request)
        if turn is not None:
            own_turn_refused(agent, request, turn=turn)
            return None
        who = _who(request.user)
        if getattr(request, "runner_token", None) is not None and runner is not None:
            detail = (f"The runner {runner.name} asked for {agent.slug}’s secrets "
                      f"without proving which machine it is, and was refused ({reason}). "
                      f"Runners sign in to Canopy as their owner, which is why {who} is "
                      f"named; it was the runner’s software, not something {who} did.")
        else:
            detail = (f"A request using {who}’s login"
                      + (f" on {runner.name}" if runner is not None else "")
                      + f" asked for {agent.slug}’s secrets and was refused: {reason}.")
        return raise_alert(
            agent, "device-proof", user=request.user, runner=runner, request=request,
            turn_id=request.META.get("HTTP_X_CANOPY_TURN_ID", "")[:120],
            detail=detail[:500], credential=refused_login.login_to_cancel(agent, request, runner))
    except Exception:  # noqa: BLE001
        logger.exception("vault device-proof alert failed for %s", agent.slug)
        return None


def _own_running_turn(agent, request):
    """The turn this refused request came from, when it was made with the login canopy-web
    issued for one of the agent's OWN turns that a machine is running now, and it carried no
    proof at all. The login is the evidence, never `X-Canopy-Turn-Id`: anyone holding the
    agent's stored token could name a running turn and be refused without a word. None for
    anything else: the stored token, a person's login, a finished turn, a bad proof."""
    from apps.harness.aws_iam_proof import PROOF_HEADER  # noqa: PLC0415 — agents→harness only here
    from apps.harness.turn_agent_tokens import turn_agent  # noqa: PLC0415 — agents→harness only here
    from apps.harness.turn_asker import serving_turn  # noqa: PLC0415 — agents→harness only here

    if (getattr(request, "runner_token", None) is not None or request.META.get("HTTP_DPOP")
            or request.META.get(PROOF_HEADER)):
        return None
    turn = serving_turn(request.user, credential=getattr(request, "auth_credential", None))
    if turn is None or turn.claimed_by_id is None:
        return None
    runs = turn_agent(turn)
    return turn if runs is not None and runs.pk == agent.pk else None


def own_turn_refused(agent, request, *, turn) -> None:
    """A resolve refused because the agent asked from inside its own running turn. A turn is
    kept apart from its machine's key on purpose and was handed its secrets when it started,
    so the refusal is the design working. An event, never an owner alert: nothing was handed
    out and there is nothing for a person to do. It names the command, so a turn that keeps
    asking can be fixed; the event's count shows how often."""
    context = request_context(request, str(turn.pk))
    command = context.get("command") or context.get("client") or "a command"
    events.record([{
        "source": "agents.credentials",
        "kind": "agent.credentials.refused",
        "level": "info",
        "key": f"{agent.slug}:own-turn:{command}"[:200],
        "summary": (f"{agent.slug}'s own turn asked for its secrets again with {command}; "
                    "refused, nothing handed out")[:300],
        "payload": {"agent": agent.slug, "turn": str(turn.pk), "runner": str(turn.claimed_by_id),
                    "runner_name": turn.claimed_by.name, "command": command,
                    "reason": "own_turn", "context": context},
    }], workspace=agent.workspace)


def unrouted_box_refused(agent, request, *, runner) -> None:
    """A resolve refused because the proving box, approved and active, does not
    run this agent. Logged and recorded as an `agent.credentials.refused` event,
    never an owner alert: nothing was handed out, the box is a known one, and the
    old alert's advice ("approve its device key") was wrong for it — routing, not
    the key, is what said no. A box that
    keeps asking shows on the event's count, and its owner can see it there."""
    try:
        logger.info("resolve of %s refused: %s does not run it", agent.slug, runner.name)

        events.record([{
            "source": "agents.credentials",
            "kind": "agent.credentials.refused",
            "level": "info",
            "key": f"{agent.slug}:refused:{runner.pk}",
            "summary": (f"{runner.name} asked for {agent.slug}'s secrets but does not run "
                        f"{agent.slug}; refused, nothing handed out")[:300],
            "payload": {"agent": agent.slug, "runner": str(runner.pk),
                        "runner_name": runner.name, "user": _who(request.user)},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 - must not turn a 401 into a 500
        logger.exception("unrouted-box event failed for %s", agent.slug)


def late_proof_refused(agent, request, *, runner) -> None:
    """A resolve refused only because a machine that serves this agent, on its own owner's
    login, sent its proof too late: a laptop that slept between signing and sending, whose next
    request works. An event, never an alert: nothing was handed out and there is nothing to do.
    A late proof from any other key or on any other login still alerts, and so does one that is
    replayed, dated ahead or wrongly signed."""
    try:
        events.record([{
            "source": "agents.credentials",
            "kind": "agent.credentials.refused",
            "level": "info",
            "key": f"{agent.slug}:late:{runner.pk}",
            "summary": (f"{runner.name} asked for {agent.slug}'s secrets with a proof signed too long before "
                        "it arrived (it slept or stalled); refused, nothing handed out")[:300],
            "payload": {"agent": agent.slug, "runner": str(runner.pk), "runner_name": runner.name,
                        "user": _who(request.user), "reason": "late_proof"},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 - must not turn a 401 into a 500
        logger.exception("late-proof event failed for %s", agent.slug)


def pending_key_refused(agent, request, *, key) -> None:
    """A resolve refused because the proof is the CALLER'S OWN machine's key, registered
    but not yet approved — a person's first session on a new laptop, typically seconds
    after it enrolled. An event, never an owner alert: nothing was handed out, the
    caller is the only one who may approve it (`runners.may_trust_device_keys`), and
    registering it already emailed them the approve link. A key that stays pending
    keeps showing on the event's count."""
    try:
        runner = key.runner
        events.record([{
            "source": "agents.credentials",
            "kind": "agent.credentials.refused",
            "level": "info",
            "key": f"{agent.slug}:pending:{key.pk}",
            "summary": (f"{runner.name} asked for {agent.slug}'s secrets before {_who(request.user)} "
                        "approved its device key; refused, nothing handed out")[:300],
            "payload": {"agent": agent.slug, "runner": str(runner.pk), "runner_name": runner.name,
                        "device_key": str(key.pk), "user": _who(request.user),
                        "reason": "key_pending"},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 - must not turn a 401 into a 500
        logger.exception("pending-key event failed for %s", agent.slug)


def wrap_waiting_for_keeper(agent, request, *, device_key) -> None:
    """A resolve refused because the machine, endorsed for this agent, has no copy of the
    vault key YET: a keeper grants it within minutes, with nobody asked
    (`zk.wrap_route`). An event, never an alert; one a keeper sits on past
    `zk.KEEPER_GRACE` is routed to the owner instead."""
    try:
        runner = device_key.runner
        events.record([{
            "source": "agents.credentials",
            "kind": "agent.credentials.refused",
            "level": "info",
            "key": f"{agent.slug}:wrap-pending:{device_key.pk}",
            "summary": (f"{runner.name} asked for {agent.slug}'s secrets before a keeper gave it the "
                        "vault key; refused, nothing handed out")[:300],
            "payload": {"agent": agent.slug, "runner": str(runner.pk), "runner_name": runner.name,
                        "device_key": str(device_key.pk), "user": _who(request.user),
                        "reason": "wrap_pending_keeper"},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001 - must not turn a 409 into a 500
        logger.exception("wrap-pending event failed for %s", agent.slug)


def _count_read(agent) -> int:
    """This resolve's place in the agent's current 5-minute window."""
    key = slot(f"vault-reads:{agent.pk}", BURST_WINDOW_S)
    cache.add(key, 0, timeout=BURST_WINDOW_S * 2)
    try:
        return int(cache.incr(key))
    except ValueError:  # evicted between add and incr
        cache.set(key, 1, timeout=BURST_WINDOW_S * 2)
        return 1


#: Repeats kept per alert row: enough to see a pattern inside the hour, bounded.
MAX_REPEATS = 20


def raise_alert(agent, kind: str, *, detail: str, refs=(), user=None, runner=None,
                turn_id: str = "", request=None, route: str = "", device_key=None, credential: dict | None = None):
    """Record an alert row and tell it through its unified alert (`UNIFIED`). Returns the
    new row, or None when it only counted against an open one this hour.

    With `request`, who asked is kept (`request_context`) — on the row the first time,
    and appended to `repeats` for each repeat the debounce swallows.

    `route` names who can act on it (kept in `context["route"]`).

    No email goes from here. A `zk-wrap-missing` is told by `vault_key_missing`
    (`apps/agents/alerts_vault_key.py`, one alert per machine; `zk` raises it); a read
    anomaly by `vault_read_anomaly` (`apps/agents/alerts_vault_read.py`, one per agent
    and kind), raised here at once. Rows are debounced per agent, kind AND runner, so
    each box a source names has its own row; `device_key` names a refused key.

    `credential` makes a `device-proof` row a question for the person whose login it is
    (`refused_login`): it has a row per login and computer, so one person's request, or one
    they can vouch for, never hides another inside the hour."""

    now = timezone.now()
    context = request_context(request, turn_id) if request is not None else {}
    software = runner_software(runner)
    if software:
        context["software"] = software
    if route:
        context["route"] = route
    if device_key is not None:
        context["device_key"] = str(device_key)
    if credential:
        context[refused_login.CREDENTIAL] = credential
    with transaction.atomic():
        # Serialise per agent so two concurrent reads cannot both open an alert.
        Agent.objects.select_for_update().filter(pk=agent.pk).first()
        recent = (AgentCredentialAlert.objects
                  .filter(agent=agent, kind=kind, runner=runner, created_at__gte=now - DEBOUNCE)
                  .order_by("-created_at"))
        if credential:
            this = refused_login.same_request(AgentCredentialAlert(context=context))
            open_ = next((r for r in recent.filter(user=user) if refused_login.same_request(r) == this), None)
        else:
            open_ = next((r for r in recent if not refused_login.person_asked(r)), None)
        if open_ is not None:
            repeats = list(open_.repeats or [])
            if len(repeats) < MAX_REPEATS:
                repeats.append({"at": now.isoformat(), "detail": detail[:300], **context})
            AgentCredentialAlert.objects.filter(pk=open_.pk).update(
                occurrences=F("occurrences") + 1, last_seen_at=now, repeats=repeats)
            return None  # the open alert's count follows at the next tick, never per read
        alert = AgentCredentialAlert.objects.create(
            agent=agent, kind=kind, detail=detail[:500], refs=list(refs)[:100],
            user=user if getattr(user, "is_authenticated", False) else None,
            runner=runner, turn_id=(turn_id or "")[:120], context=context,
            notified={"unified": UNIFIED.get(kind, "")},
        )
    _record_event(agent, alert)
    _raise_unified(agent, kind, refused_login.person_asked(alert))
    return alert


def _raise_unified(agent, kind: str, person: int | None = None) -> None:
    """Raise (or update) a read anomaly's unified alert now, not at the next tick: its
    person is told as the read happens, as the email used to. Best-effort — the tick's
    reconcile reports the same alert."""
    if UNIFIED.get(kind) != READ_ANOMALY:
        return
    try:
        from apps.attention.alerts import raise_now  # noqa: PLC0415 — loads before the app registry

        from .. import alerts_vault_read  # noqa: PLC0415 — alerts_vault_read imports this module

        raised = alerts_vault_read.raise_one(agent, kind, person)
        if raised is not None:
            raise_now(READ_ANOMALY, raised)
    except Exception:  # noqa: BLE001 — an alert hiccup must not deny a runner its secrets
        logger.exception("vault_read_anomaly alert failed for %s", agent.slug)


def _who(user) -> str:
    return getattr(user, "email", "") or "someone"


#: Request headers worth keeping on an alert — identity, never a value. The canopy CLI
#: sends the first four on every call (`orchestrator/provenance.py`); `proof_missing` is
#: its reason for sending no device proof (`device_key.proof_headers`).
_CONTEXT_HEADERS = (
    ("client", "HTTP_X_CANOPY_CLIENT"),
    ("user_agent", "HTTP_USER_AGENT"),
    ("parent_session", "HTTP_X_CANOPY_PARENT_SESSION"),
    ("claude_session", "HTTP_X_CANOPY_CLAUDE_SESSION"),
    ("proof_missing", "HTTP_X_CANOPY_PROOF_MISSING"),
    ("command", "HTTP_X_CANOPY_COMMAND"),
    ("purpose", "HTTP_X_CANOPY_READ_PURPOSE"),
)


#: `context["via"]` when the request came on a runner's own token, which signs in as
#: the runner's owner: the alert is the box's doing, not the person's.
RUNNER_TOKEN = "runner-token"


def request_context(request, turn_id: str = "") -> dict:
    """Who asked, as far as the request says and canopy-web can resolve: the headers
    above plus what the named turn IS (`turn_summary`). Best-effort, never raises."""
    out: dict = {}
    try:
        for key, header in _CONTEXT_HEADERS:
            value = " ".join(str(request.META.get(header, "")).split())[:200]
            if value:
                out[key] = value
        if getattr(request, "runner_token", None) is not None:
            out["via"] = RUNNER_TOKEN
        if refusal_kind(request):
            out["refusal"] = refusal_kind(request)
        if getattr(request, SIGNER_ATTR, ""):
            out["signer"] = getattr(request, SIGNER_ATTR)
        if getattr(request, FACTS_ATTR, None):
            out[refused_login.FACTS] = getattr(request, FACTS_ATTR)
        login = _login_facts(request)
        if login:
            out["login"] = login
        turn = turn_summary(turn_id or request.META.get("HTTP_X_CANOPY_TURN_ID", ""))
        if turn:
            out["turn"] = turn
    except Exception:  # noqa: BLE001 — context is an addition to the alert, never its failure
        logger.exception("vault alert context failed")
    return out


def _login_facts(request) -> dict:
    """What the login itself proves about where the request came from (`turn_asker.login_facts`)."""
    from apps.harness.turn_asker import login_facts  # noqa: PLC0415 — agents→harness only here

    return login_facts(getattr(request, "user", None), getattr(request, "auth_credential", None))


def runner_software(runner) -> dict:
    """What `runner` was running when the alert fired, and what canopy-web expected it
    to run — so a stale box is visible in the alert itself (a box refusing on old code is
    easier to diagnose with the versions shown).
    `{"reported": {name: version}, "expected": {name: version}, "stale": [names]}`;
    {} with no runner. Best-effort, never raises."""
    if runner is None:
        return {}
    from apps.harness import runner_refresh  # noqa: PLC0415 — agents→harness only here

    out: dict = {}
    try:
        reported = runner_refresh.versions(runner)
        expected = {"runner code": runner.expected_code_sha()[:12],
                    "canopy": runner.expected_canopy_version()}
        expected = {k: v for k, v in expected.items() if v}
        stale = []
        sha, want = runner.code_sha or "", runner.expected_code_sha()
        if sha and want and sha != want:
            stale.append("runner code")
        out = {"reported": reported, "expected": expected, "stale": stale}
    except Exception:  # noqa: BLE001 — an addition to the alert, never its failure
        logger.exception("vault alert runner software failed")
    return out if (out.get("reported") or out.get("expected")) else {}


def turn_summary(turn_id: str) -> dict:
    """What a turn id names, for the agent's admins: its agent (or project), origin,
    status, runner, chat session and who started it — never its prompt or transcript.
    {"id", "found": False} when the id names no turn (a mistyped or forged header is
    itself worth seeing)."""
    raw = (turn_id or "").strip()
    if not raw:
        return {}
    from apps.harness.models import Turn  # noqa: PLC0415 — agents→harness only here

    try:
        tid = uuid.UUID(raw)
    except ValueError:
        return {"id": raw[:120], "found": False}
    t = (Turn.objects.select_related("agent", "claimed_by", "initiator_user",
                                     "chat_session__agent", "chat_session__workspace")
         .filter(pk=tid).first())
    if t is None:
        return {"id": raw, "found": False}
    # A chat turn targets its conversation, not the agent (turn_targets_agent_xor_
    # project_xor_session), so the agent is the conversation's — else the email said
    # "a session's canopy_web_chat turn".
    agent = t.agent if t.agent_id else (t.chat_session.agent if t.chat_session_id else None)
    out = {"id": raw, "found": True, "origin": t.origin, "status": t.status,
           "agent": agent.slug if agent is not None else "",
           "project": getattr(t, "project", "") or "",
           "runner": t.claimed_by.name if t.claimed_by_id else "",
           "started_by": t.initiator_user.email if t.initiator_user_id else "",
           "created_at": t.created_at.isoformat() if t.created_at else ""}
    if t.chat_session_id:
        out["chat_session"] = str(t.chat_session_id)
        out["chat_url"] = wslinks.scoped_url(t.chat_session.workspace,
                                             f"/sessions/{t.chat_session_id}")
    return out


#: A turn's origin in an owner's words, not the enum.
_ORIGIN_WORDS = {"canopy_web_chat": "Canopy chat", "slack": "Slack", "email": "email",
                 "canopy_scheduler": "scheduled", "api": "API",
                 "site_message": "a host site's message"}


def _where_from(login: dict) -> str:
    """Whether canopy KNOWS which machine asked, or only what the request said about itself."""
    if login.get("kind") == "stored":
        return ("Which machine: not proven. The request used the agent's stored login, which works from "
                "anywhere it is copied to, so any turn named here is only what the request said.")
    if login.get("runner"):
        return f"Which machine: {login['runner']}. Canopy issued the login used to that machine alone."
    return ""


def context_lines(context: dict) -> list[str]:
    """`context` as short plain lines for the email and the alert list."""
    lines = []
    where = _where_from(context.get("login") or {})
    if where:
        lines.append(where)
    turn = context.get("turn") or {}
    if turn.get("found"):
        origin = turn.get("origin") or ""
        kind = " ".join(x for x in (_ORIGIN_WORDS.get(origin, origin), "turn") if x)
        what = turn.get("agent") or turn.get("project")
        bits = [f"during {what}’s {kind}" if what else f"during a {kind}"]
        if turn.get("started_by"):
            bits.append(f"started by {turn['started_by']}")
        if turn.get("runner"):
            bits.append(f"on {turn['runner']}")
        lines.append("When: " + ", ".join(bits) + f" (turn {turn['id']})")
        if turn.get("chat_url"):
            lines.append(f"The conversation: {turn['chat_url']}")
        elif turn.get("chat_session"):
            lines.append(f"Chat session: {turn['chat_session']}")
    elif turn.get("id"):
        lines.append(f"Turn {turn['id']}: no such turn on canopy-web")
    if context.get("proof_missing"):
        lines.append(f"Why the caller sent no proof: {context['proof_missing']}")
    if context.get("command"):
        lines.append(f"The command that asked: {context['command']}")
    client = context.get("user_agent") or context.get("client")
    if client:
        lines.append(f"Client: {client}")
    if context.get("claude_session"):
        lines.append(f"Claude session: {context['claude_session']}")
    software = context.get("software") or {}
    if software.get("reported"):
        lines.append("Software on the box: " + ", ".join(
            f"{k} {v}" for k, v in software["reported"].items()))
    if software.get("expected"):
        lines.append("Canopy expects: " + ", ".join(
            f"{k} {v}" for k, v in software["expected"].items()))
    if software.get("stale"):
        lines.append("The box is NOT on the code Canopy expects ("
                     + ", ".join(software["stale"])
                     + "), so an old version may be the cause: check its update on the "
                       "runner page.")
    return lines


#: The Security tab's section each kind is read in: a refused device proof among the
#: agent's machines (approve, revoke), the rest in the alert list beside the read history.
_ANCHOR = {"device-proof": "cred-device-keys", "zk-wrap-missing": "cred-device-keys"}


def anchor(kind: str) -> str:
    return _ANCHOR.get(kind, "cred-alerts")


#: What happened and what to do, by kind, for the agent's owner: read on a phone, by someone who
#: did not cause it and does not know how canopy works. It ends with the one question only they
#: can answer. `{agent}` is the agent, `{login}` whose login was used, `{computer}` the computer.
_LOGIN = ("If not, someone else may have that login, so replace it. Yours is under Settings, then Connections, "
          "then “Personal access tokens”. An agent's is on its Security page.")
_DO = {
    "no-turn": ("{computer} opened {agent}'s saved logins at a time when {agent} was not working.\n\n"
                "Were you, or someone you know, using that computer then? If yes, close this. If not, press "
                "Pause to stop the computer, then remove its access: someone may have stolen it."),
    "no-turn-check": ("{computer} opened {agent}'s saved logins while {agent} was not working, and says it was only "
                      "a check.\n\nWas someone checking it? If yes, close this. If not, press Pause to stop the "
                      "computer, then remove its access."),
    "burst": ("{agent}'s saved logins were opened many more times than usual within five minutes. That can be "
              "{agent} stuck repeating itself, or someone copying them.\n\nIs {agent} busy with work you know "
              "about? If yes, close this. If not, put {agent} on hold, which stops new work until you release it."),
    "device-proof": ("Nothing was given out. Someone using {login}'s login asked for {agent}'s saved logins, but not "
                     "from a computer Canopy could recognise.\n\nDid you, or someone you know, just try something "
                     "new on a computer? If yes, close this. " + _LOGIN),
    "device-proof:unknown-key": ("Nothing was given out. A computer nobody has approved asked for {agent}'s saved "
                                 "logins, using {login}'s login.\n\nDid you just set up a new computer for {agent}? "
                                 "If yes, open this and approve it. If not, do not approve it. " + _LOGIN),
    "device-proof:bad-proof": ("Nothing was given out. {computer} asked for {agent}'s saved logins, using {login}'s "
                               "login, and the security check failed. This can happen when a laptop wakes from sleep."
                               "\n\nDo you know that computer? If yes, close this. " + _LOGIN),
    # The machine's software asked, on the login it borrows from its owner.
    "device-proof:runner": ("Nothing was given out, and you did nothing wrong. {computer} asked for {agent}'s saved "
                            "logins without showing which computer it is.\n\nDo you know that computer? If yes, "
                            "close this. If not, press Pause to stop it."),
}

#: What each kind means, after the details: why Canopy watches for it.
_WHY = {
    "no-turn": ("Why Canopy tells you: a machine should only read an agent's secrets while it is "
                "running one of the agent's turns. Reading them at any other time is what a stolen "
                "or misused runner token looks like."),
    "no-turn-check": ("Why Canopy tells you: the \"check\" label is the caller's own word, not proof."),
    "burst": ("Why Canopy tells you: a normal turn reads an agent's secrets a few times, not dozens. "
              "A burst can be a loop, or someone copying them."),
    "device-proof": ("Nothing was handed out. An agent's secrets only go to machines you approved, and "
                     "this request did not prove it came from one."),
}


def refusal_kind(request) -> str:
    """Which refusal a `device-proof` is, for `_DO`: "" when the request sent no proof,
    "unknown-key" for a good proof by a key nobody approved, "bad-proof" for one that did
    not verify (expired, replayed)."""
    return getattr(request, REFUSAL_ATTR, "")


#: Set on the request by `credential_resolve.device_key_from_proof`.
REFUSAL_ATTR = "canopy_proof_refusal"
#: The name of the approved computer whose key signed a refused proof, set there too.
SIGNER_ATTR = "canopy_proof_signer"
#: What `refused_login.nothing_to_do` judges, set there too.
FACTS_ATTR = "canopy_refusal_facts"


def what_to_do(alert) -> str:
    """What happened and what to do, in the owner's words: the whole of what they are sent."""
    context = alert.context or {}
    variant = "runner" if context.get("via") == RUNNER_TOKEN else context.get("refusal", "")
    if variant == "bad-proof" and not context.get("signer"):
        variant = ""  # no approved computer signed it: nothing says it is one they know
    text = _DO.get(f"{alert.kind}:{variant}") or _DO.get(alert.kind, "")
    computer = context.get("signer") or (alert.runner.name if alert.runner_id else "") or "A computer"
    return (text.replace("{agent}", alert.agent.display_name or alert.agent.slug)
            .replace("{computer}", computer).replace("{login}", _who(alert.user)))


def why(alert) -> str:
    """Why Canopy watches for `alert`'s kind."""
    return _WHY.get(alert.kind, "")


def _record_event(agent, alert) -> None:
    try:

        events.record([{
            "source": "agents.credentials",
            "kind": "agent.credentials.alert",
            "level": "warn",
            "key": f"{agent.slug}:alert:{alert.kind}",
            "summary": f"vault alert for {agent.slug}: {alert.detail}"[:300],
            "payload": {"agent": agent.slug, "kind": alert.kind, "refs": alert.refs,
                        "alert": alert.pk, "notified": alert.notified},
        }], workspace=agent.workspace)
    except Exception:  # noqa: BLE001
        logger.exception("vault alert event failed for %s", agent.slug)


def alerts_for(agent, *, limit: int = 50) -> list[dict]:
    # Only kinds the API can describe: a row of a kind that no longer exists (`github-expiry`)
    # fails response validation and would turn the whole list into a 500,
    # the page every alert email links to.
    known = [kind for kind, _ in AgentCredentialAlert.KIND_CHOICES]
    qs = (AgentCredentialAlert.objects.filter(agent=agent, kind__in=known)
          .select_related("user", "runner").order_by("-created_at")[:limit])
    return [{
        "id": a.pk, "kind": a.kind, "detail": a.detail, "refs": list(a.refs or []),
        "user_email": a.user.email if a.user_id else "",
        "runner": str(a.runner_id) if a.runner_id else "",
        "runner_name": a.runner.name if a.runner_id else "",
        "turn_id": a.turn_id, "occurrences": a.occurrences,
        "context": a.context or {}, "repeats": list(a.repeats or []),
        # Told: by its unified alert (every row now), or by the email older rows had.
        "notified": bool((a.notified or {}).get("unified") or (a.notified or {}).get("emailed")
                         or (a.notified or {}).get("pushed")),
        "told_with": next(iter(((a.notified or {}).get("already_told") or {}).values()), ""),
        "created_at": a.created_at, "last_seen_at": a.last_seen_at,
    } for a in qs]
