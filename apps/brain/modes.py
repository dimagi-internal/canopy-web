"""The modes of Canopy Brain: what a run reads, when one starts and which learners' questions it asks.

A mode is how a learner reads, declared once here (`MODES`); everything that differs by mode asks `mode_of`. Most modes
ask one learner's own questions. `general` asks several learners' in ONE reading of each session: it holds no findings
of its own, and each finding is filed under the learner whose question it answers (`lanes`), so what people agreed to,
who reads it, how repeats fold and who may set it are those learners' rules, unchanged.

The modes stand side by side: a learner of each can be aimed at the same place and compared (what one read does not
count as read for another). To add one: a row here, a learner for it (`registry.LEARNERS`), its lens in `brain-learn`."""
from __future__ import annotations

from dataclasses import dataclass

from apps.agents.models import Agent, AgentProject

from .models import ABOUT_A_PERSON, AGGREGATE, GENERAL, INDIVIDUAL, MEMORY, PROJECT, SYSTEM, LearningGroup

#: What a target can be aimed at.
WORKSPACE, ONE_PROJECT, GROUP, AGENT, PERSON = "workspace", "project", "group", "agent", "person"
#: The purposes of the project learners that read in a mode of their own.
JUDGE, TEAM = "judge", "team"


@dataclass(frozen=True)
class Mode:
    slug: str
    #: What a target of it may be aimed at.
    takes: frozenset
    #: The learners whose questions a run asks, by slug; none: the run's learner's own.
    asks: tuple[str, ...] = ()
    #: It reads only sessions canopy has closed (`staleness.finished_q`), and a run starts as soon as one is due
    #: (`targets.start_finished`), not only at its schedule's times.
    when_finished: bool = False
    #: The runs a day a new target may start (None: the target's own default).
    runs_a_day: int | None = None
    #: Whether an admin aims it from the brain page (`state.learners`).
    on_page: bool = True


MODES = {m.slug: m for m in (
    Mode("system", frozenset({WORKSPACE, ONE_PROJECT, AGENT})),
    Mode("patterns", frozenset({WORKSPACE, ONE_PROJECT, AGENT}), on_page=False),
    Mode("project", frozenset({ONE_PROJECT, GROUP})),
    Mode("team", frozenset({ONE_PROJECT, GROUP})),
    Mode("judge", frozenset({ONE_PROJECT})),
    Mode("person", frozenset({PERSON}), on_page=False),
    Mode("general", frozenset({WORKSPACE, ONE_PROJECT}), asks=("system-learning", "project-learning"),
         when_finished=True, runs_a_day=24),
)}
_BY_CLASS = {SYSTEM: "system", AGGREGATE: "patterns", PROJECT: "project", INDIVIDUAL: "person", MEMORY: "person",
             GENERAL: "general"}


def mode_of(cap) -> Mode:
    """The mode `cap` (a `BrainCapability`) reads in: its class's, or for a project learner its purpose's."""
    purpose = (cap.purposes or [""])[0]
    if cap.purpose_class == PROJECT and purpose in (JUDGE, TEAM):
        return MODES[purpose]
    return MODES[_BY_CLASS[cap.purpose_class]]


def kind_of(subject) -> str:
    """What a target's subject is: `targets.Subject`, None for the workspace itself."""
    for cls, kind in ((AgentProject, ONE_PROJECT), (LearningGroup, GROUP), (Agent, AGENT)):
        if isinstance(subject, cls):
            return kind
    return WORKSPACE if subject is None else PERSON


def refusal(cap, subject) -> str:
    """Why a target of `cap` may not be aimed at `subject`, or ""."""
    kind = kind_of(subject)
    if kind in mode_of(cap).takes:
        return ""
    if cap.purpose_class in ABOUT_A_PERSON:
        return f"{cap.slug} learns about one person: aim it at that person"
    return {
        PERSON: f"{cap.slug} does not learn about one person",
        AGENT: f"{cap.slug} takes no agent: only a system learner does",
        GROUP: f"{cap.slug} takes no learning group: only a learner that learns for a project's readers does",
        WORKSPACE: f"{cap.slug} learns for a project's readers: aim it at a project",
    }[kind]
