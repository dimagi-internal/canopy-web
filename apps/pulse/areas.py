"""Busy areas: which part of the system suddenly carries far more (or far less) work than it did, week by week.

An AREA is one of three things work gathers around:

  agent    an agent's runs (`turn.enqueued` / `turn.finished` facts, by `agent_slug`);
  tool     a family of canopy's own MCP tools (`mcp.call` facts, `meta.tool` folded by `tool_family`);
  project  the runs in sessions tied to a workspace project by a `core` or `adjacent` `brain.SourceLink`.

Per area and week it counts the work (runs, or calls for a tool), the distinct people behind it and the
failures (a run failed or lost, a call not ok). Each week is then judged against its TRAILING baseline, the mean of
the `BASELINE_WEEKS` weeks before it (`judge`):

  spike   at least `SPIKE_RATIO` times the baseline, at least `MIN_CHANGE` more than it, from at least `MIN_PEOPLE`
          people. One is enough: a power user leaning hard on an area is as good a lead as many people trying it;
  growth  `GROWTH_WEEKS` rises in a row, at least `MIN_CHANGE` in all, from at least `MIN_PEOPLE` people;
  drop    at most 1 / `SPIKE_RATIO` of the baseline and at least `MIN_CHANGE` below it, in a week that is over (the
          current week is still growing, so it never reads as a drop).

A week carries at most one flag: spike before growth before drop. Like the rest of Pulse it is computed on read from
the fact log alone, plus two metadata reads: the source links (for projects) and which learners are aimed at an
agent or a project (`brain.BrainTarget`), so a screen can say whether Brain is already watching a busy area.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from django.db.models import Count, Q
from django.db.models.functions import TruncDate

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import project_read_q
from apps.brain.models import BrainSource, BrainTarget, SourceLink
from apps.events import activity
from apps.events.models import Activity

from .counts import _day_to_week
from .weeks import Week

AGENT, TOOL, PROJECT = "agent", "tool", "project"
#: A product's area (`apps/products`), judged from its weekly numbers by `pulse.products.busy`, keyed
#: `<product>/<area key>`.
AREA = "area"
SPIKE, GROWTH, DROP, FAILING = "spike", "growth", "drop", "failing"

#: The weeks before a week that make its baseline (their mean).
BASELINE_WEEKS = 4
#: A spike is at least this many times the baseline; a drop at most its inverse.
SPIKE_RATIO = 2.0
#: The least absolute change (runs or calls) a flag needs, so a small area doubling is not news.
MIN_CHANGE = 30
#: The least distinct people a spike or growth needs. One: a single power user's jump is worth learning from, and the
#: people column says how many were behind it.
MIN_PEOPLE = 1
#: The least errors in a week before a foundation is said to be failing more.
MIN_ERRORS = 5
#: Rises in a row that make sustained growth.
GROWTH_WEEKS = 3
#: Areas a page shows at most: the most recently flagged first.
MOST_AREAS = 20

# ---- MCP tool families ----------------------------------------------------------------------------------------
#: A tool whose name starts with one of these words is in that family, whatever follows (`brain_read`, `kb_search`).
FAMILY_PREFIXES = {"kb": "kb", "brain": "brain", "knowledge": "knowledge", "site": "site", "recipe": "recipe",
                   "hcp": "preference"}
#: Families of two words, found anywhere in the name (`list_workspace_apps`, `create_act_as_request`).
FAMILY_PAIRS = ("workspace_app", "dynamic_view", "learning_target", "act_as", "runner_fleet", "mail_thread")
#: Families of one word, found anywhere in the name, the first in this order winning (`agents_list_turns` is a turn
#: tool, `get_runner_credential_status` a runner one).
FAMILY_NOUNS = ("session", "turn", "task", "project", "schedule", "approval", "runner", "vault", "credential",
                "agent", "workspace", "member")
#: Words that say what a tool does, not what it is about: skipped when the family is the first other word.
VERBS = frozenset(("get", "list", "create", "update", "delete", "set", "add", "remove", "patch", "put", "post",
                   "read", "run", "start", "stop", "close", "open", "search", "recheck", "retire", "answer", "act",
                   "on", "by", "my", "to", "the", "of", "for", "mcp"))


def _singular(word: str) -> str:
    return word[:-1] if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us")) else word


def tool_family(tool: str) -> str:
    """The family a canopy MCP tool is counted in. A client's `mcp__<server>__` prefix is dropped; then the first
    match of `FAMILY_PREFIXES` (the first word), `FAMILY_PAIRS`, `FAMILY_NOUNS` (anywhere), else the first word
    that is not a verb, singular (`list_events` is `event`)."""
    name = tool.lower()
    if name.startswith("mcp__"):
        name = name.split("__", 2)[-1]
    words = [_singular(w) for w in name.split("_") if w]
    if not words:
        return tool or "?"
    if words[0] in FAMILY_PREFIXES:
        return FAMILY_PREFIXES[words[0]]
    joined = "_".join(words)
    for pair in FAMILY_PAIRS:
        if f"_{pair}_" in f"_{joined}_":
            return pair
    for noun in FAMILY_NOUNS:
        if noun in words:
            return noun
    return next((w for w in words if w not in VERBS), words[0])


# ---- judging a series -------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Flag:
    index: int  # into the series judged
    kind: str
    value: int
    baseline: float


def judge(values: list[int], people: list[int], partial: list[bool]) -> list[Flag]:
    """The flags of a weekly series, oldest first, for every week that has `BASELINE_WEEKS` weeks before it (the
    first ones are only a baseline). `people` and `partial` are per week, like `values`."""
    out = []
    for i in range(BASELINE_WEEKS, len(values)):
        v = values[i]
        base = sum(values[i - BASELINE_WEEKS:i]) / BASELINE_WEEKS
        many = people[i] >= MIN_PEOPLE
        if many and v >= SPIKE_RATIO * base and v - base >= MIN_CHANGE:
            kind = SPIKE
        elif (many and i >= GROWTH_WEEKS and all(values[j - 1] < values[j] for j in range(i - GROWTH_WEEKS + 1, i + 1))
              and v - values[i - GROWTH_WEEKS] >= MIN_CHANGE):
            kind = GROWTH
        elif not partial[i] and v * SPIKE_RATIO <= base and base - v >= MIN_CHANGE:
            kind = DROP
        else:
            continue
        out.append(Flag(i, kind, v, round(base, 1)))
    return out


def judge_failing(errors: list[int], work: list[int]) -> list[Flag]:
    """The weeks a foundation (sign-in, agent access) failed more than it did: at least `MIN_ERRORS` errors, and a share
    of its use at least `SPIKE_RATIO` times that of the `BASELINE_WEEKS` before it. More use brings more errors, so it
    is the share that is judged; how much it is used is never news. `value` and `baseline` are errors per 100 uses."""
    out = []
    for i in range(BASELINE_WEEKS, len(errors)):
        before = range(i - BASELINE_WEEKS, i)
        base = 100 * sum(errors[j] for j in before) / max(1, sum(work[j] for j in before))
        share = 100 * errors[i] / max(1, work[i])
        if errors[i] >= MIN_ERRORS and share > 0 and share >= SPIKE_RATIO * base:
            out.append(Flag(i, FAILING, round(share), round(base, 1)))
    return out


# ---- counting ---------------------------------------------------------------------------------------------------

@dataclass
class Area:
    kind: str
    key: str
    work: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    failed: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    people: dict[str, set] = field(default_factory=lambda: defaultdict(set))


def with_baseline(shown: list[Week]) -> list[Week]:
    """`shown` with the `BASELINE_WEEKS` weeks before its first in front."""
    first = shown[0]
    before = [Week(start=first.start - dt.timedelta(weeks=n), end=first.start - dt.timedelta(weeks=n - 1),
                   partial=False) for n in range(BASELINE_WEEKS, 0, -1)]
    return before + list(shown)


def _fold(row, area: Area, k: str, *, enqueued: bool, failed: bool) -> None:
    n = row["n"]
    if enqueued:
        area.work[k] += n
        if row["actor_kind"] == Activity.USER and row["actor_id"]:
            area.people[k].add(row["actor_id"])
    elif failed:
        area.failed[k] += n


def count_areas(slugs: list[str], weeks: list[Week], *, agents_only: bool = False) -> dict[tuple[str, str], Area]:
    """{(kind, key): Area} over `slugs` for `weeks`: three grouped reads of the fact log and one of source links
    (`agents_only`: one read, the agents)."""
    areas: dict[tuple[str, str], Area] = {}

    def area(kind: str, key: str) -> Area:
        return areas.setdefault((kind, key), Area(kind, key))

    if not weeks or not slugs:
        return areas
    of = _day_to_week(weeks)
    facts = (Activity.objects.filter(workspace_id__in=slugs, at__gte=weeks[0].start, at__lt=weeks[-1].end).order_by()
             .annotate(day=TruncDate("at", tzinfo=dt.UTC)))
    turns = facts.filter(kind__in=(activity.TURN_ENQUEUED, activity.TURN_FINISHED))
    shape = ("day", "kind", "meta__status", "actor_id", "actor_kind")

    def is_failed(row) -> bool:
        return row["meta__status"] in ("failed", "lost")

    for row in turns.exclude(agent_slug="").values(*shape, "agent_slug").annotate(n=Count("id")):
        if (k := of(row["day"])) is not None:
            _fold(row, area(AGENT, row["agent_slug"]), k, enqueued=row["kind"] == activity.TURN_ENQUEUED,
                  failed=is_failed(row))

    if agents_only:
        return areas

    for row in (facts.filter(kind=activity.MCP_CALL).values("day", "meta__tool", "meta__ok", "actor_id", "actor_kind")
                .annotate(n=Count("id"))):
        if (k := of(row["day"])) is not None and isinstance(row["meta__tool"], str):
            a = area(TOOL, tool_family(row["meta__tool"]))
            _fold(row, a, k, enqueued=True, failed=False)
            if row["meta__ok"] is False:
                a.failed[k] += row["n"]

    projects: dict[str, set[str]] = defaultdict(set)
    for ref, subject in (SourceLink.objects.filter(
            subject_type=SourceLink.PROJECT_SUBJECT, tier__in=(SourceLink.CORE, SourceLink.ADJACENT),
            source__kind=BrainSource.SESSION, source__workspace_id__in=slugs).values_list("source__ref", "subject")):
        projects[f"session:{ref}"].add(subject)
    if projects:
        for row in (turns.filter(meta__thread__in=list(projects)).values(*shape, "meta__thread")
                    .annotate(n=Count("id"))):
            if (k := of(row["day"])) is not None:
                for subject in projects[row["meta__thread"]]:
                    _fold(row, area(PROJECT, subject), k, enqueued=row["kind"] == activity.TURN_ENQUEUED,
                          failed=is_failed(row))
    return areas


# ---- what a page shows -----------------------------------------------------------------------------------------

def agent_names(slugs) -> dict[str, tuple[str, str]]:
    """{agent slug: (name, its page)}; one since deleted has no entry."""
    return {slug: (name or slug, f"/w/{ws}/agents/{slug}")
            for slug, name, ws in Agent.objects.filter(slug__in=slugs).values_list("slug", "name", "workspace_id")}


def _names(flagged: list[Area], root_slug: str, viewer) -> dict[tuple[str, str], tuple[str, str, list[str] | None]]:
    """(label, href, learners aimed at it) per flagged area. A tool family has no learner to aim (None). A project
    `viewer` may not read (a personal one), or one since deleted, gets no entry: the caller drops it."""
    out: dict[tuple[str, str], tuple[str, str, list[str] | None]] = {}
    agents = {a.key for a in flagged if a.kind == AGENT}
    projects = {int(a.key) for a in flagged if a.kind == PROJECT and a.key.isdecimal()}
    aimed: dict[tuple[str, str], list[str]] = defaultdict(list)
    if agents or projects:
        for slug, pk, learner in (BrainTarget.objects.filter(Q(agent__slug__in=agents) | Q(project_id__in=projects))
                                  .values_list("agent__slug", "project_id", "capability__slug")):
            if slug:
                aimed[(AGENT, slug)].append(learner)
            if pk:
                aimed[(PROJECT, str(pk))].append(learner)
    for slug, (name, href) in agent_names(agents).items():
        out[(AGENT, slug)] = (name, href, sorted(set(aimed[(AGENT, slug)])))
    for pk, handle, name, ws in AgentProject.objects.filter(project_read_q(viewer), pk__in=projects).values_list(
            "pk", "handle", "name", "workspace_id"):
        out[(PROJECT, str(pk))] = (name or handle, f"/w/{ws}/projects/{handle}", sorted(set(aimed[(PROJECT, str(pk))])))
    for a in flagged:
        if a.kind == TOOL:
            out[(TOOL, a.key)] = (f"{a.key} tools", f"/w/{root_slug}/activity", None)
        elif a.kind == AGENT and (a.kind, a.key) not in out:  # since deleted: the fact log still names it
            out[(a.kind, a.key)] = (a.key, "", sorted(set(aimed[(a.kind, a.key)])))
    return out


def busy(counted: dict[tuple[str, str], Area], shown: list[Week], *, root_slug: str, viewer) -> dict:
    """The busy-areas block of a workspace's pulse, from `count_areas` over `with_baseline(shown)`: every area flagged
    in a shown week, with its numbers for the shown weeks and its flags, the most recently flagged first. A project is shown only to a `viewer` who may read
    it."""
    weeks = with_baseline(shown)
    keys = [w.key for w in weeks]
    partial = [w.partial for w in weeks]
    flagged: list[tuple[Area, list[Flag]]] = []
    for a in counted.values():
        flags = judge([a.work[k] for k in keys], [len(a.people[k]) for k in keys], partial)
        if flags:
            flagged.append((a, flags))
    flagged.sort(key=lambda af: (-af[1][-1].index, -af[1][-1].value, af[0].kind, af[0].key))
    names = _names([a for a, _ in flagged], root_slug, viewer)
    flagged = [(a, f) for a, f in flagged if (a.kind, a.key) in names][:MOST_AREAS]
    shown_keys = keys[BASELINE_WEEKS:]
    return {
        "baseline_weeks": BASELINE_WEEKS, "spike_ratio": SPIKE_RATIO, "min_change": MIN_CHANGE,
        "min_people": MIN_PEOPLE, "growth_weeks": GROWTH_WEEKS,
        "areas": [{
            "kind": a.kind, "key": a.key, "label": names[(a.kind, a.key)][0], "href": names[(a.kind, a.key)][1],
            "learners": names[(a.kind, a.key)][2],
            "work": [a.work[k] for k in shown_keys], "people": [len(a.people[k]) for k in shown_keys],
            "failed": [a.failed[k] for k in shown_keys],
            "flags": [{"week": weeks[f.index].start.date(), "kind": f.kind, "value": f.value, "baseline": f.baseline}
                      for f in flags],
        } for a, flags in flagged],
    }
