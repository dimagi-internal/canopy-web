"""THE list of Pulse measures: every number Pulse shows is declared here once — what it is called, which
question it answers (its lens), who may see it (its tier), its unit, which way is better, and its formula.

A screen draws from this list and never names a measure itself, so adding one is one entry here.
Activity (runs, tokens) is never a measure of value on its own; it appears as `runs`, labelled for
what it is, or as the denominator of a share. Labels follow `docs/ui-vocabulary.md` (a run, never a turn).

Tiers, the rule `service` applies before anything is counted:
  MEMBER  anyone in the workspace: totals for the workspace, and their own numbers. No person named.
  ADMIN   whoever runs it (`logs.read`): how the platform and its agents are doing, and the
          per-agent and per-person tables.
The system page (superusers, every organisation) shows the ORG and BUILDER lenses as totals only.
"""
from __future__ import annotations

import statistics
from collections.abc import Callable
from dataclasses import dataclass

from .counts import Counts

MEMBER, ADMIN = "member", "admin"
UP, DOWN, NEUTRAL = "up", "down", ""
COUNT, PERCENT, DAYS, RATIO = "count", "percent", "days", "ratio"

#: A habit: someone who used it on this many days of a week.
REGULAR_DAYS = 3


@dataclass(frozen=True)
class Lens:
    key: str
    label: str
    question: str
    tier: str


ORG = Lens("org", "Adoption", "Is it spreading and sticking — and what got done?", MEMBER)
BUILDER = Lens("builder", "Platform", "Is the platform getting more reliable, and doing more on its own?", ADMIN)
LEARNING = Lens("learning", "Learning",
                "Is Brain working: does it see enough, do its findings get decided, and do its fixes hold?", ADMIN)
YOU = Lens("you", "You", "Is it doing more for you, for less of your effort?", MEMBER)
LENSES = (ORG, BUILDER, LEARNING, YOU)


@dataclass(frozen=True)
class Measure:
    key: str
    lens: Lens
    label: str
    unit: str
    better: str
    help: str
    value: Callable[[Counts, Counts | None], float | int | None]
    #: One of the few a lens leads with: chosen for what it says about value, never activity.
    headline: bool = False
    #: Where to look into it, relative to the workspace (`/w/<ws>/<href>`); "" when no page says more.
    href: str = ""


def _pct(n: int, d: int) -> float | None:
    return None if not d else round(100.0 * n / d, 1)


def _wpct(n: float, d: float) -> float | None:
    """A weighted share, as a percent (weights are frame / drawn, so the sums are not counts)."""
    return None if not d else round(100.0 * n / d, 1)


def _returning(c: Counts, prev: Counts | None) -> int | None:
    return None if prev is None else len(set(c.people_days) & set(prev.people_days))


def _top_share(c: Counts) -> float | None:
    return _pct(max(c.turns_by_person.values()), sum(c.turns_by_person.values())) if c.turns_by_person else None


def _effective_people(c: Counts) -> float | None:
    """1 / sum of each person's squared share of the sessions read: 1 when Brain learns from one person, n when evenly
    from n."""
    total = sum(c.read_by_person.values())
    return round(1 / sum((n / total) ** 2 for n in c.read_by_person.values()), 1) if total else None


def _effective_people_measure(c: Counts, p: Counts | None) -> float | None:
    return _effective_people(c)


MEASURES: tuple[Measure, ...] = (
    # ---- adoption: is it spreading and sticking, and what got done -----------------------------------
    Measure("people_regular", ORG, f"People on {REGULAR_DAYS}+ days", COUNT, UP,
            f"People who used it on {REGULAR_DAYS} or more days of the week: a habit, not a visit.",
            lambda c, p: sum(1 for d in c.people_days.values() if d >= REGULAR_DAYS),
            headline=True, href="settings/members"),
    Measure("people_active", ORG, "People active", COUNT, UP,
            "People who did anything here this week: a chat, a message, a task, a setting.",
            lambda c, p: len(c.people_days), href="settings/members"),
    Measure("people_returning", ORG, "Came back", COUNT, UP,
            "People active this week who were also active the week before.", _returning, headline=True),
    Measure("people_new", ORG, "New people", COUNT, UP,
            "People whose first activity here was this week.", lambda c, p: len(c.first_seen),
            href="settings/members"),
    Measure("agents_shared", ORG, "Agents used by 2+ people", COUNT, UP,
            "Agents more than one person worked with: shared tools, not one person's assistant.",
            lambda c, p: sum(1 for n in c.agent_people.values() if n >= 2), href="agents"),
    Measure("tasks_done", ORG, "Tasks done", COUNT, UP,
            "Board tasks finished this week, by agents and people.", lambda c, p: c.tasks_done,
            headline=True, href="tasks"),
    Measure("failed_pct", ORG, "Runs that failed", PERCENT, DOWN,
            "Share of finished agent runs that failed or were lost (a stopped run is not a failure).",
            lambda c, p: _pct(c.turns_failed, c.turns_done + c.turns_failed), href="analytics"),
    # ---- platform: reliability, autonomy, and the learning loop ---------------------------------------
    Measure("runs", BUILDER, "Runs", COUNT, NEUTRAL,
            "Agent runs started. Activity, not value: read it beside what finished and what failed.",
            lambda c, p: c.turns, href="analytics"),
    Measure("runs_failed", BUILDER, "Runs failed or lost", COUNT, DOWN,
            "Finished runs that failed or were lost.", lambda c, p: c.turns_failed,
            headline=True, href="analytics"),
    Measure("unattended_pct", BUILDER, "Runs no person started", PERCENT, UP,
            "Share of runs a schedule, trigger or another agent started: work that happens without asking.",
            lambda c, p: _pct(c.turns_unattended, c.turns), headline=True, href="schedules"),
    Measure("findings_raised", LEARNING, "Findings raised", COUNT, NEUTRAL,
            "New findings from Learning: problems its learners saw in the sessions they read.",
            lambda c, p: c.findings_raised, href="brain"),
    Measure("findings_decided", LEARNING, "Findings decided", COUNT, UP,
            "Findings accepted, dismissed or done for the first time. "
            "Raised without decided is a loop left open.",
            lambda c, p: c.findings_decided, href="brain"),
    Measure("decision_days", LEARNING, "Days to decide a finding", DAYS, DOWN,
            "Median days from a finding being raised to its first decision, over the ones decided this week.",
            lambda c, p: statistics.median(c.decision_days) if c.decision_days else None, href="brain"),
    Measure("findings_came_back", LEARNING, "Findings that came back", COUNT, DOWN,
            "Findings raised again after they were marked done: fixes that did not hold.",
            lambda c, p: c.findings_came_back, href="brain"),
    Measure("top_person_pct", BUILDER, "Busiest person's share", PERCENT, DOWN,
            "Share of person-started runs that came from the single busiest person: how much it rests on one person.",
            lambda c, p: _top_share(c), headline=True, href="analytics"),
    # ---- learning: is Brain working? (the brain research project's docs/metrics.md) ------------------------------
    Measure("open_stale", LEARNING, "Findings waiting 21+ days", COUNT, DOWN,
            "Findings raised 21 or more days before the week ended and still not decided: the loop left open.",
            lambda c, p: c.open_stale, headline=True, href="brain"),
    Measure("fix_held_pct", LEARNING, "Fixes that held 30 days", PERCENT, UP,
            "Of the findings marked done four to five weeks before, the share not raised again within 30 days.",
            lambda c, p: _pct(c.fix_held, c.fix_cohort), href="brain"),
    Measure("fixed_unprompted", LEARNING, "Fixed with no one asking", COUNT, UP,
            "Findings marked done this week by an agent in a run no person asked for (a schedule, a learning run, its "
            "own work): Brain improving the system on its own.",
            lambda c, p: c.fixed_unprompted, href="brain"),
    Measure("fixed_with_evidence_pct", LEARNING, "Fixes that say what fixed them", PERCENT, UP,
            "Of the findings marked done this week, the share carrying a reference to what fixed them (a pull "
            "request, commit or task), given when done or added since. Done without one is a claim nobody can check.",
            lambda c, p: _pct(c.fixed_with_refs, c.fixed), href="brain"),
    Measure("fixed_with_test_pct", LEARNING, "Fixes proven by a test", PERCENT, UP,
            "Of the findings marked done this week, the share whose references include a regression test (one that "
            "failed before the fix and passes after it), given when done or added since.",
            lambda c, p: _pct(c.fixed_with_test, c.fixed), href="brain"),
    Measure("fix_improved_pct", LEARNING, "Fixes whose numbers improved", PERCENT, UP,
            "Of the findings marked done 14 to 21 days before the week began that state an outcome signal (an agent's "
            "failed runs, or an MCP tool's errors) with enough runs or calls to judge, the share whose rate fell in "
            "the 14 days after the fix against the 14 before (a two-proportion test at 5%).",
            lambda c, p: _pct(c.fix_signal_improved, c.fix_signal_judged), href="brain"),
    Measure("fixes_reopened", LEARNING, "Fixes reopened", COUNT, DOWN,
            "Findings marked done that someone set back to open or accepted this week: a fix the people said did not "
            "do it.", lambda c, p: c.reopened, href="brain"),
    Measure("days_to_fix", LEARNING, "Days to fix a finding", DAYS, DOWN,
            "Median days from a finding being raised to it being marked done, over the ones done this week.",
            lambda c, p: statistics.median(c.fix_days) if c.fix_days else None, href="brain"),
    Measure("effective_people", LEARNING, "People Brain learns from", RATIO, UP,
            "The effective number of people whose sessions Brain read: 1 when it learns from one person, more when "
            "evenly from more.", _effective_people_measure, href="brain"),
    Measure("audit_precision_pct", LEARNING, "Findings right (random audit)", PERCENT, UP,
            "Of findings drawn at random from everything Brain raised and labelled by a person who did not see how "
            "sure it was, the weighted share that were right. Unlike acceptance, nobody chose which to judge.",
            lambda c, p: _wpct(c.audit_right, c.audit_right + c.audit_wrong), headline=True, href="brain"),
    Measure("audit_recall_pct", LEARNING, "Problems Brain caught (random audit)", PERCENT, UP,
            "Of the problems a person named in sessions drawn at random from what Brain read, without seeing what it "
            "found, the weighted share Brain had also raised.",
            lambda c, p: _wpct(c.audit_caught, c.audit_issues), headline=True, href="brain"),
    Measure("audit_incidence", LEARNING, "Problems per audited session", RATIO, DOWN,
            "Problems a person named per randomly drawn session: the outcome Brain exists to bring down.",
            lambda c, p: round(c.audit_issues / c.audit_sessions, 2) if c.audit_sessions else None, href="brain"),
    Measure("audit_brier", LEARNING, "Calibration error", RATIO, DOWN,
            "How far Brain's stated confidence was from whether audited findings were right (the Brier score: 0 is "
            "perfect, 0.25 is a coin toss).",
            lambda c, p: round(c.audit_brier / c.audit_brier_weight, 3) if c.audit_brier_weight else None,
            href="brain"),
    Measure("sessions_read", LEARNING, "Sessions Brain read", COUNT, UP,
            "Sessions the learning runs read this week.", lambda c, p: c.sessions_read, href="brain"),
    Measure("open_findings", LEARNING, "Findings waiting", COUNT, DOWN,
            "Findings raised and not yet decided when the week ended.", lambda c, p: c.open_findings, href="brain"),
    Measure("predictions_held_pct", LEARNING, "Predictions that held", PERCENT, UP,
            "Of the findings' predictions checked this week, the share that came true.",
            lambda c, p: _pct(c.predictions_held, c.predictions_checked), href="brain"),
    Measure("shadow_agreed_pct", LEARNING, "Agreed with the auto-decider", PERCENT, UP,
            "Of the findings people decided that the shadow auto-decider had a proposal for, the share decided as it "
            "proposed. It must stay high, over many decisions, before it may act.",
            lambda c, p: _pct(c.shadow_agreed, c.shadow_decided), href="brain"),
    # ---- you: what it did for the person looking -------------------------------------------------------
    Measure("you_messages", YOU, "Messages you sent", COUNT, NEUTRAL,
            "Your messages to agents: your effort.", lambda c, p: c.messages, href="sessions"),
    Measure("you_runs_done", YOU, "Runs finished for you", COUNT, UP,
            "Agent runs you started that finished.", lambda c, p: c.turns_done, headline=True, href="sessions"),
    Measure("you_leverage", YOU, "Finished runs per message", RATIO, UP,
            "Work that finished for each message you sent.",
            lambda c, p: round(c.turns_done / c.messages, 1) if c.messages else None, headline=True),
    Measure("you_tasks_done", YOU, "Tasks you closed", COUNT, UP,
            "Board tasks you marked done.", lambda c, p: c.tasks_done, headline=True, href="tasks"),
)

BY_KEY = {m.key: m for m in MEASURES}


def of_lens(lens: Lens) -> list[Measure]:
    return [m for m in MEASURES if m.lens is lens]


def series(measure: Measure, counts: dict[str, Counts], week_keys: list[str],
           earlier: Counts | None = None) -> list[float | int | None]:
    """`measure` for each week in `week_keys` (oldest first); `earlier` is the week before the first."""
    out, prev = [], earlier
    for k in week_keys:
        c = counts[k]
        out.append(measure.value(c, prev))
        prev = c
    return out
