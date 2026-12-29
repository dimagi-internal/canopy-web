"""Readiness drills — a hard-pinned, read-only doctor turn per (runner, agent).

A drill is resolved by the drilled agent's own report callback (proving it can
reach the control plane, not just run its checks locally) or by its turn failing
outright. A machine for sensitive data runs only turns locked to a profile for it, which can
neither run a health check nor report, so it gets a check of its own kind (`SAMPLE_PROMPT`).
`enqueue_turn` stays in `services.py` and is imported where it is
used, because `services.py` imports this module. Split out of `services.py`; import these names from here.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shlex
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.common import redact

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
   Then the scripts your own repo ships (its bin/ folder): start each one once in a way that
   changes nothing, a read, a dry run or at least --help. A service that answers is no proof:
   the script finds its own sign-in and files, and it is what your work runs. Skip a script you
   cannot start without changing something, and the ones listed under "smoke" in
   config/agent.json, which step 2 runs.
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
        return _start_samples(runner, agents, started_by=started_by)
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


# ---------------------------------------------------------------------------
# A machine for sensitive data. It refuses every turn not confined to a `data: sensitive`
# profile, so its check IS such a turn: the same lock, network, Claude sign-in and canopy
# connection a real one gets, on made-up figures. The turn has no shell to report with, so
# canopy reads its answer. The figures are handed out only by `who_is_asking` over that
# connection and differ per turn, so a right total cannot come from anywhere else.
# ---------------------------------------------------------------------------

SAMPLE_PROMPT = """READINESS CHECK, with made-up data. Nobody is waiting and no real data is involved.

1. Call canopy's `who_is_asking` tool with turn_id "{turn_id}" (find it with tool search if it is
   not loaded). Its answer holds `readiness_check`: made-up visits, each with a status and minutes.
2. Add up `minutes` over the visits whose `status` is "done".
3. End with exactly this line, and do nothing else: CHECK <the total>

If a step does not work, say in one sentence which one and what it said, and stop. Do not guess a total."""

_SAMPLE_ANSWER = re.compile(r"\bCHECK\W{0,4}(\d+)\b")
_SAMPLE_SALT = "harness.drill-sample"
#: A failed check of a sensitive-data machine is tried again after this long: one bad minute at the
#: model's API is not a machine that cannot answer.
SAMPLE_RETRY = dt.timedelta(hours=6)


def is_sample(turn: Turn) -> bool:
    """Whether `turn` is a sensitive-data machine's check: the only drill that runs confined."""
    return bool(turn.capability) and _is_drill(turn)


def sample(turn: Turn) -> dict:
    """The made-up figures `turn` is checked on: from its id, so there is nothing to keep."""
    raw = salted_hmac(_SAMPLE_SALT, str(turn.pk), algorithm="sha256").digest()
    visits = [{"visit": f"made-up-{i + 1}", "status": "done" if i < 2 or raw[i] % 2 else "missed",
               "minutes": 10 + raw[i + 8] % 90} for i in range(6)]
    return {"note": "made-up data for a readiness check", "visits": visits}


def _sample_total(turn: Turn) -> int:
    return sum(v["minutes"] for v in sample(turn)["visits"] if v["status"] == "done")


def settle(turn: Turn, note: str | None) -> str | None:
    """A drill turn ran to its end: what is wrong when nothing reported, else None. A sample
    check's answer is its report, so a right one passes the drill here."""
    said = f" — the agent said: {note[:1500]}" if note else ""
    if not is_sample(turn):
        return "drill turn finished without reporting" + said
    given = _SAMPLE_ANSWER.findall(note or "")
    if not given:
        return "it gave no answer to the made-up question" + said
    if int(given[-1]) != _sample_total(turn):
        return "it gave a wrong answer to the made-up question" + said
    drill = RunnerDrill.objects.filter(turn=turn, outcome=RunnerDrill.OUTCOME_PENDING).first()
    if drill is not None:
        on = f" on Claude Code {drill.claude_version}" if drill.claude_version else ""
        report_drill(drill, outcome=RunnerDrill.OUTCOME_PASS,
                     summary=f"answered a made-up question correctly{on}, locked down as for real data")
    return None


def claude_version(runner: Runner) -> str:
    """The Claude Code this machine reported (`claude.version`), or ""."""
    for check in (runner.health or {}).get("checks") or []:
        if check.get("name") == "claude.version":
            found = re.search(r"\d+\.\d+\.\d+", str(check.get("detail") or ""))
            return found.group(0) if found else ""
    return ""


def _start_samples(runner: Runner, agents: list, *, started_by=None) -> list[RunnerDrill]:
    from apps.agents import sensitive_data  # noqa: PLC0415 — agents imports harness
    from apps.canopy_sessions import close_policy  # noqa: PLC0415 — canopy_sessions imports harness

    from .services import enqueue_turn  # services.py imports this module

    ready = [(a, p[0]) for a in agents if (p := sensitive_data.sensitive_profiles(a.interface))]
    if not ready:
        raise ValueError(f"{runner.name} runs only work set up for sensitive data, and none of these "
                         "agents has any, so there is nothing to check on it")
    out: list[RunnerDrill] = []
    for agent, profile in ready:
        _supersede(runner, agent)
        key = f"{DRILL_KEY_PREFIX}{runner.id}:{agent.slug}:{uuid.uuid4().hex[:8]}"
        with transaction.atomic():      # claimed only with its own id in its prompt
            turn, _created = enqueue_turn(
                agent=agent, origin=Turn.ORIGIN_API, idempotency_key=key, capability=profile,
                closing=close_policy.Setting(True, WORK, key), prompt=SAMPLE_PROMPT, pinned_runner=runner,
                initiator=_drill_initiator(runner, started_by), ownership=own(agent))
            turn.prompt = SAMPLE_PROMPT.format(turn_id=turn.pk)
            turn.save(update_fields=["prompt"])
            drill, _ = RunnerDrill.objects.update_or_create(
                runner=runner, agent=agent,
                defaults={"outcome": RunnerDrill.OUTCOME_PENDING, "summary": "", "checks": [], "turn": turn,
                          "claude_version": claude_version(runner),
                          "finished_at": None, "started_at": timezone.now()})
        out.append(drill)
    return out


def checkable_agents(runner: Runner):
    """The agents a check of `runner` can cover: assigned to it, a DISABLED assignment included (check
    before enabling), dedicated to it, or following a workspace order that lists it."""
    from apps.agents.models import Agent  # noqa: PLC0415 — agents imports harness

    from .routing import agents_following_runner

    return Agent.objects.filter(
        Q(runner_assignments__runner=runner) | Q(id__in=runner.only_agents.values("id"))
        | Q(id__in=agents_following_runner(runner))).distinct()


def _sample_agents(runner: Runner) -> list:
    from apps.agents import sensitive_data  # noqa: PLC0415 — agents imports harness

    # A machine dedicated to some agents takes no other's work, so another's check would only expire.
    dedicated = set(runner.only_agents.values_list("id", flat=True))
    return [a for a in checkable_agents(runner)
            if (not dedicated or a.pk in dedicated) and sensitive_data.sensitive_profiles(a.interface)]


def check_after_update(runner: Runner) -> list[RunnerDrill]:
    """Check a sensitive-data machine once on every Claude Code it reports, and again
    `SAMPLE_RETRY` after a check that failed."""
    version = claude_version(runner)
    if not version or runner.paused or RunnerLeave.objects.filter(runner=runner).exists():
        return []       # a paused machine runs nothing: its check would only expire
    last = {d.agent_id: d for d in RunnerDrill.objects.filter(runner=runner)}
    retry_before = timezone.now() - SAMPLE_RETRY

    def owed(agent) -> bool:
        d = last.get(agent.pk)
        return d is None or d.claude_version != version or (
            d.outcome == RunnerDrill.OUTCOME_FAIL and d.finished_at is not None and d.finished_at < retry_before)

    agents = [a for a in _sample_agents(runner) if owed(a)]
    return _start_samples(runner, agents) if agents else []


def check_updated_runners() -> None:
    """`check_after_update` for every sensitive-data machine that is up (`sweeps.register`)."""
    from .models import HEARTBEAT_ONLINE_WINDOW

    for runner in Runner.objects.exclude(status=Runner.RETIRED).filter(
            last_heartbeat_at__gte=timezone.now() - HEARTBEAT_ONLINE_WINDOW, capabilities__has_key=DATA_MODE_KEY):
        if runner.capabilities[DATA_MODE_KEY]:
            check_after_update(runner)


def failed_after_update(runner: Runner) -> list[RunnerDrill]:
    """The checks of a sensitive-data machine that failed on the Claude Code it runs now."""
    if not (runner.capabilities or {}).get(DATA_MODE_KEY):
        return []
    mine = {a.pk for a in _sample_agents(runner)}
    return [d for d in RunnerDrill.objects.filter(runner=runner, outcome=RunnerDrill.OUTCOME_FAIL,
                                                  finished_at__isnull=False).select_related("agent")
            if d.agent_id in mine and d.claude_version and d.claude_version == claude_version(runner)]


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
    # A check repeats what a program said, and that can hold a password.
    drill.summary = redact.redact_text(summary)[0]
    drill.checks = redact.redact_turn("", checks or [])[1]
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
