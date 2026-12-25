"""Readiness drills — a hard-pinned, read-only doctor turn per (runner, agent).

A drill is resolved by the drilled agent's own report callback (proving it can
reach the control plane, not just run its checks locally) or by its turn failing
outright. `enqueue_turn` stays in `services.py` and is imported where it is
used, because `services.py` imports this module. Split out of `services.py`; import these names from here.
"""
from __future__ import annotations

import datetime as dt
import json
import shlex
import uuid

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from .models import (
    Runner,
    RunnerDrill,
    RunnerLeave,
    Turn,
)
from .runner_requirements import DATA_MODE_KEY
from .session_ownership import own

# ---------------------------------------------------------------------------
# Readiness drills — a hard-pinned, read-only doctor turn per (runner, agent),
# resolved by the drilled agent's own report callback (proving it can reach
# the control plane) or by the turn failing outright.
# ---------------------------------------------------------------------------

DRILL_PROMPT = """READINESS CHECK — READ-ONLY. You are the agent "{agent_slug}".
Find out whether you can work in THIS environment, and what the person who looks after
you should fix. Then report, and stop.

What you are made of, as canopy records it. Check only for what you have; something you
were never given is not a fault:
{facts}

1. If your job uses services of its own (a tool, a sign-in, a data source), try each one
   with a harmless read. A service you cannot use is a PROBLEM TO TELL SOMEONE ABOUT, never
   a reason you cannot run: you still do everything that does not need it.
2. Run your health check. It looks at the rest, decides the result and reports it for you:

   canopy agent doctor --slug {agent_slug} --facts {facts_json} --report "{report_url}"

   Add one --problem "<what is wrong, and what would fix it>" for each problem from step 1.
   When it says the report was accepted, you are finished: do nothing more.

Change nothing: take NO outward action — no emails, no posts, no board writes, no deploys —
with one exception, the report. It is MANDATORY and ALREADY AUTHORIZED: it is how this
check returns its answer, not a message to anyone. Do NOT stop to ask for approval; nobody is there
to give it, and a check that ends without reporting looks exactly like a machine that
cannot reach canopy. Report whatever you found, including a failure you could not fix.

Only if that command does not run, or does not know those options, send the report yourself (the
link is the permission, so no login is needed):

   curl -s -X POST "{report_url}" -H "Content-Type: application/json" \\
     -d '{{"outcome": "warn", "summary": "<what you found, in one paragraph>"}}'

   "pass" = nothing is wrong. "warn" = you can work, and something needs fixing.
   "fail" = you cannot work here at all."""


def _facts_argument(facts: dict) -> str:
    """The facts as the check's command takes them, without the secrets' names: an agent's
    own rules may block any command that names one of its secrets, and the health check only
    asks whether it has any (`[]`: it has none; left out: read the machine's own file)."""
    given = {k: v for k, v in facts.items() if k != "secrets" or not v}
    return shlex.quote(json.dumps(given))


def drill_facts(facts: dict) -> str:
    """What an agent is made of (`apps.agents.facts.facts_of`), said in words."""
    from apps.agents import facts as agent_facts

    code = {
        agent_facts.GITHUB: f"on GitHub ({facts['github_repo'] or 'repo'})",
        agent_facts.CANOPY: "kept by canopy itself, with no GitHub repo (you need no GitHub access)",
        agent_facts.NONE: "none recorded in canopy",
    }[facts["code_host"]]
    mail = {
        "hosted": f"{facts['mail']['address']}, kept by canopy (not Gmail)",
        "google": f"{facts['mail']['address']}, in Gmail",
        "none": "none (you need no mailbox)",
    }[facts["mail"]["kind"]]
    return "\n".join([
        f"- Code: {code}",
        f"- Mail: {mail}",
        f"- Google account: {facts['google_account'] or 'none'}",
        f"- Own canopy login: {'yes' if facts['canopy_login'] else 'none'}",
        f"- Secrets: {', '.join(facts['secrets']) or 'none'}",
    ])


#: A readiness check's report link carries its own permission: whoever holds
#: the link may report THAT run's result, and nothing else. The run is named by
#: (drill id, started_at) because the row is reused per (runner, agent) — an old
#: link must not be able to answer a newer run.
_DRILL_REPORT_SALT = "harness.drill-report"
_DRILL_REPORT_MAX_AGE = 2 * 24 * 3600


def drill_report_token(drill: RunnerDrill) -> str:
    from django.core import signing

    return signing.dumps({"d": drill.pk, "s": drill.started_at.isoformat()},
                         salt=_DRILL_REPORT_SALT)


def drill_report_token_ok(drill: RunnerDrill, token: str) -> bool:
    from django.core import signing

    if not token or drill.started_at is None:
        return False
    try:
        body = signing.loads(token, salt=_DRILL_REPORT_SALT, max_age=_DRILL_REPORT_MAX_AGE)
    except signing.BadSignature:
        return False
    return body == {"d": drill.pk, "s": drill.started_at.isoformat()}


#: The `initiator_via` of the system initiator every drill turn carries.
DRILL_VIA = "drill"


def _drill_initiator(runner, started_by=None):
    from . import initiator as who
    return who.system(via=DRILL_VIA, accountable=started_by or runner.owner)


#: How many checks one box runs at a time. Checking every agent at once started them all
#: together: the box was so busy that tools timed out while starting, and each agent
#: reported them as broken.
DRILLS_AT_ONCE = 3


def hold_back_drills(runner: Runner, candidates: list[Turn]) -> list[Turn]:
    """A claim's candidates, less the drill turns while this box already runs
    `DRILLS_AT_ONCE` of them. They stay queued; everything else is claimed as ever."""
    if not any(_is_drill(t) for t in candidates):
        return candidates
    if drill_turns().filter(claimed_by=runner, status__in=(Turn.CLAIMED, Turn.RUNNING)).count() < DRILLS_AT_ONCE:
        return candidates
    return [t for t in candidates if not _is_drill(t)]


def _is_drill(turn: Turn) -> bool:
    """`drill_turn_q`, for a turn already read."""
    from . import initiator as who

    return (turn.initiator_kind == who.SYSTEM and turn.initiator_via == DRILL_VIA
            and turn.idempotency_key.startswith(DRILL_KEY_PREFIX))


def drill_turn_q() -> Q:
    """For a Turn queryset: a drill turn. Matched on the initiator, which only canopy sets
    (`initiator.system`), AND the key prefix — never the prefix alone: keys are
    unique only per workspace and the poster picks them, so anyone could key a
    turn `drill:…` and have it expired and cancelled as a stale readiness check."""
    from . import initiator as who

    return Q(initiator_kind=who.SYSTEM, initiator_via=DRILL_VIA,
             idempotency_key__startswith=DRILL_KEY_PREFIX)


def drill_turns():
    """Every drill turn (`drill_turn_q`)."""
    return Turn.objects.filter(drill_turn_q())


def start_drill(runner: Runner, agents: list, *, started_by=None) -> list[RunnerDrill]:
    """Fan a readiness drill out over `agents`: reset each (runner, agent)
    RunnerDrill to pending and enqueue one hard-pinned, read-only doctor turn
    per agent. Drills queue behind real executing turns (the one-executing-turn
    constraint) — they never interrupt live work.

    `started_by` is the person who asked (the runner's owner or one of its
    admins); it is recorded as the turn's accountable person, so they can read
    the drill turn they started. The caller has already checked who may drill
    which agent (`api.start_runner_drill`)."""
    from .services import enqueue_turn  # services.py imports this module

    if RunnerLeave.objects.filter(runner=runner).exists():
        # A leaving box claims nothing new, and its leave would send the drill to
        # another box — whose run would then report into this box's drill row.
        raise ValueError(f"{runner.name} is leaving: a readiness check of it would never run there")
    if (runner.capabilities or {}).get(DATA_MODE_KEY):
        # Such a box refuses every turn not confined to a profile that handles sensitive data,
        # a check's included: it would report every agent as unable to run where it runs fine.
        raise ValueError(f"{runner.name} runs only conversations set up for sensitive data, so a "
                         "readiness check cannot run on it")
    drills: list[RunnerDrill] = []
    from apps.agents.facts import facts_of  # noqa: PLC0415
    from apps.canopy_sessions import close_policy  # noqa: PLC0415 — canopy_sessions imports harness

    for agent in agents:
        _supersede(runner, agent)
        key = f"{DRILL_KEY_PREFIX}{runner.id}:{agent.slug}:{uuid.uuid4().hex[:8]}"
        drill, _ = RunnerDrill.objects.update_or_create(
            runner=runner, agent=agent,
            defaults={"outcome": RunnerDrill.OUTCOME_PENDING, "summary": "", "checks": [],
                      "finished_at": None, "started_at": timezone.now()},
        )
        # The link authorizes the report, not the reporter's identity: an agent
        # reporting as its own canopy login was 404'd whenever that login was
        # not linked to the agent row, and a drill
        # that cannot report reads exactly like a box that cannot reach canopy.
        report_url = (f"{settings.CANOPY_PUBLIC_BASE_URL}/api/harness/drills/{drill.id}/report"
                      f"?t={drill_report_token(drill)}")
        facts = facts_of(agent)
        turn, _created = enqueue_turn(
            agent=agent,
            origin=Turn.ORIGIN_API,
            idempotency_key=key,
            # A check that found the agent can work closes its own session (its problems are
            # listed on the runner's page); one that found it cannot stays to be read.
            closing=close_policy.Setting(True, WORK, key),
            prompt=DRILL_PROMPT.format(agent_slug=agent.slug, report_url=report_url,
                                       facts=drill_facts(facts),
                                       # On its command line, so an agent with no canopy
                                       # login of its own is checked on the same facts.
                                       facts_json=_facts_argument(facts)),
            pinned_runner=runner,
            # A readiness drill is canopy checking a box; whoever started it
            # (the runner's owner by default) is the person it is run for.
            initiator=_drill_initiator(runner, started_by),
            ownership=own(agent),
        )
        drill.turn = turn
        drill.save(update_fields=["turn"])
        drills.append(drill)
    return drills


#: How long a drill may wait for its runner. A readiness check answers "can this
#: box run the agent NOW"; one that has waited a day for a paused or offline box
#: answers nothing, and every other queued turn waits for its runner forever.
DRILL_EXPIRY = dt.timedelta(hours=24)

#: Every drill turn's idempotency key starts with this (`start_drill`). With the
#: system initiator (`drill_turns`), not the RunnerDrill FK, it identifies a drill
#: turn: a re-drill points the row at its new turn, and the old one is then
#: linked to nothing.
DRILL_KEY_PREFIX = "drill:"


def _cancel(turn: Turn, note: str) -> None:
    from .services import finish_turn  # services.py imports this module

    finish_turn(turn, status=Turn.CANCELLED, result_note=note, allow_queued=True)


def _supersede(runner: Runner, agent) -> None:
    """A re-drill replaces the (runner, agent) check still waiting to run."""
    for turn in drill_turns().filter(status=Turn.QUEUED, pinned_runner=runner, agent=agent,
                                     idempotency_key__startswith=f"{DRILL_KEY_PREFIX}{runner.id}:"):
        _cancel(turn, "cancelled: a newer readiness check of this runner replaced it")


def cancel_for_leaving(turn: Turn, runner: Runner) -> None:
    """A drill of a runner that is leaving: failed and cancelled, never run elsewhere
    (its report would mark this box ready from another machine's run)."""
    summary = f"cancelled: {runner.name} is leaving, so it was never checked"
    RunnerDrill.objects.filter(turn=turn, outcome=RunnerDrill.OUTCOME_PENDING).update(
        outcome=RunnerDrill.OUTCOME_FAIL, summary=summary, finished_at=timezone.now())
    _cancel(turn, summary)


def expire_stale_drills() -> int:
    """Close readiness drills still QUEUED after DRILL_EXPIRY, their drill marked
    failed with the runner's situation — the box was paused, offline or retired
    the whole time, which is the drill's answer. Lazy, from the claim loop."""
    from .claim import runner_situation

    cutoff = timezone.now() - DRILL_EXPIRY
    count = 0
    for turn in (drill_turns().filter(status=Turn.QUEUED, created_at__lt=cutoff)
                 .select_related("pinned_runner")):
        box = turn.pinned_runner
        why = ("its runner was retired" if box is not None and box.status == Runner.RETIRED
               else runner_situation(box) if box is not None else "it had no runner")
        summary = f"expired, never ran within a day: {why}"
        RunnerDrill.objects.filter(turn=turn, outcome=RunnerDrill.OUTCOME_PENDING).update(
            outcome=RunnerDrill.OUTCOME_FAIL, summary=summary, finished_at=timezone.now())
        _cancel(turn, f"cancelled: readiness check {summary}")
        count += 1
    return count


def report_drill(drill: RunnerDrill, *, outcome: str, summary: str,
                 checks: list[dict] | None = None) -> RunnerDrill:
    """The drilled agent's own callback — proves this environment can reach the
    control plane, not just run its checks locally."""
    if outcome not in (RunnerDrill.OUTCOME_PASS, RunnerDrill.OUTCOME_WARN, RunnerDrill.OUTCOME_FAIL):
        raise ValueError(f"outcome must be pass|warn|fail, got {outcome!r}")
    drill.outcome = outcome
    drill.summary = summary
    drill.checks = checks or []
    drill.finished_at = timezone.now()
    drill.save(update_fields=["outcome", "summary", "checks", "finished_at"])
    if drill.turn_id:
        from apps.canopy_sessions import close_policy  # noqa: PLC0415 — canopy_sessions imports harness

        close_policy.work_changed(WORK, drill.turn.idempotency_key)
    return drill


#: The work a check's session is for (`canopy_sessions.close_policy`); its ref is the turn's idempotency key, because
#: the RunnerDrill row is reused by the next check of the same (runner, agent).
WORK = "readiness_drill"


def session_outcome(session):
    """Whether the check `session` ran found the agent able to work. The report IS the drill's last act, so nothing more is owed after it."""
    from apps.canopy_sessions.close_policy import Outcome  # noqa: PLC0415 — canopy_sessions imports harness

    drill = RunnerDrill.objects.filter(turn__idempotency_key=session.work_ref).first()
    if drill is None:
        return Outcome(False, "a newer readiness check replaced this one", final=True)
    if drill.outcome == RunnerDrill.OUTCOME_PASS:
        return Outcome(True, "the readiness check passed", final=True)
    if drill.outcome == RunnerDrill.OUTCOME_WARN:
        return Outcome(True, "the agent can work here; its problems are on the runner's page", final=True)
    return Outcome(False, "the readiness check failed" if drill.outcome == RunnerDrill.OUTCOME_FAIL
                   else "the readiness check has not reported", final=True)
