"""What an output needs next, and from whom: the one rule that sorts the Learning page, so no screen works it out again.

- `answer`: the fix turns on a choice only a person makes (`judgment.route` is `owner`), put to them as its question.
- `start`: nothing is left to choose and learning is still at least `SURE` sure (`judgment.sure_now`, which falls with age); an agent can do it once it is asked.
- `working`: someone took it up (`accepted`).
- `wait`: too little to act on yet: held by its run, under `SURE` by now, never rated, or not seen again lately (faded);
  or its question is older than its words (`judgment.out_of_date`), and waits to be said again.
- `read`: words to read, not a problem to fix (`READING`).
- `watch`: a fix went out and it is too soon to say the problem stopped (`opinions.after`).
- `closed`: stopped, dismissed or merged away, or done and since come back as a finding of its own.

A question waits for its answer however unsure learning is of it: only the ranking (`review.score`) puts it lower."""
from __future__ import annotations

from apps.agents.models import Agent, AgentProject

from . import findings, judgment, opinions
from .models import BrainOutput, LearningGroup

ANSWER, START, WORKING, WATCH, WAIT, READ, CLOSED = "answer", "start", "working", "watch", "wait", "read", "closed"
#: The kinds of output that are something to read.
READING = ("update_draft", "contributor_page")
#: How sure learning must be before a finding is offered as ready to start: more likely right than not.
SURE = 0.5


def of(out: BrainOutput, *, faded: bool, sure: float | None, after: str = "") -> str:
    """What `out` needs next; `faded` is `findings.faded` of it, `sure` its `judgment.sure_now` and `after` its
    `opinions.after`, which the caller reads once per page (`after` only where done ones are among them)."""
    if out.status not in findings.FOLDS_INTO:
        return WATCH if after == opinions.WATCHING else CLOSED
    if out.kind in READING:
        return READ
    if out.status == findings.ACCEPTED:
        return WORKING
    j = out.judgment or {}
    if faded or j.get("route") == judgment.HOLD:
        return WAIT
    if j.get("route") == judgment.OWNER:
        return WAIT if judgment.out_of_date(out) else ANSWER
    return START if (sure or 0) >= SURE else WAIT


def question(out: BrainOutput) -> str:
    """The one yes-or-no question `out` puts to a person, or "" when it asks none or only one older than its words."""
    return "" if judgment.out_of_date(out) else judgment.asked(out.judgment)


def outdated_question(out: BrainOutput) -> str:
    """The question an open `out` asked before its words last changed, or ""."""
    return judgment.asked(out.judgment) if out.status in findings.FOLDS_INTO and judgment.out_of_date(out) else ""


def about(rows) -> dict[int, str]:
    """What each of `rows` is about, by name: its project, learning group or agent. "" for canopy as a whole and for a
    person, whom the page never names here. For rows the reader already sees, each kind read once."""
    ids = {o.pk: (o.subject_project_id, o.subject_group_id, o.subject_agent_id) for o in rows}

    def names(model, at: int) -> dict[int, str]:
        wanted = {i[at] for i in ids.values() if i[at] is not None}
        return dict(model.objects.filter(pk__in=wanted).values_list("pk", "name")) if wanted else {}

    projects, groups, agents = names(AgentProject, 0), names(LearningGroup, 1), names(Agent, 2)
    return {pk: projects.get(p) or groups.get(g) or agents.get(a) or "" for pk, (p, g, a) in ids.items()}
