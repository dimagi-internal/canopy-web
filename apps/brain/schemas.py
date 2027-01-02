"""Pydantic schemas for /api/me/learning."""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from apps.common.schemas import StrictModel


class LearningClassOut(StrictModel):
    name: str = Field(description="individual | memory | project | system.")
    learns_about: str
    summary: str = Field(description="What agreeing means, in the words the person is shown.")
    seen_by: str = Field(description="Who sees what it produces.")
    on: bool


class LearningOut(StrictModel):
    on: bool = Field(description="Whether you have agreed to any class.")
    since: dt.datetime | None = None
    classes: list[LearningClassOut]
    workspaces: list[str] = Field(description="Workspaces the consent covers; empty means all of yours.")
    include_new: bool
    standing_rules: list[dict[str, str]]
    directives: list[str]


class LearningIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    classes: list[str] = Field(description="Every class you agree to; at least one. Ending it all is DELETE.")
    workspaces: list[str] | None = Field(
        None, description="Empty means every workspace you are in. Omit to keep. A workspace you have left is dropped.")
    include_new: bool | None = Field(
        None, description="With workspaces set: whether ones you join later are covered too. Omit to keep.")
    standing_rules: list[dict[str, str]] | None = Field(
        None, description="Deny-only rules, each naming the learner, purpose, class and/or workspace it denies. Omit to keep.")
    directives: list[str] | None = Field(None, description="Words every reader is shown. Omit to keep.")


class SourceLinkOut(StrictModel):
    project: str = Field(description="The project's handle in the session's workspace.")
    name: str
    tier: str = Field(description="core | adjacent | candidate | rejected.")
    how: str = Field(description="dispatched | signals | judged | declared.")


class LearningSourceOut(StrictModel):
    session_id: uuid.UUID
    excluded: bool
    elsewhere: bool = Field(False, description="It worked on something of another organisation, so no learning here reads it.")
    projects: list[SourceLinkOut] = Field(
        default_factory=list, description="Projects of yours this session is tied to; only ones you may read.")


class PersonLinkIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    tier: Literal["core", "rejected"] = Field(description="`core`: it belongs to the project. `rejected`: it does not, and stays rejected.")


class AgentLinkIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    tier: Literal["core", "adjacent"]


class CapabilityOut(StrictModel):
    slug: str
    name: str
    description: str
    purpose_class: str
    subject_type: str
    purposes: list[str]
    source_kinds: list[str]
    output_kinds: list[str]
    audience: list[str]
    operators: list[str] = Field(default_factory=list, description="The agents that may run it, by slug: only those "
                                 "of your own organisations (each runs it only where it lives and below).")
    entry: str = Field("", description="The plugin command a run starts with.")
    enabled: bool
    scope: str = Field("full", description="How much of a session it reads: full, conversation, userinput or opening.")


class CapabilityIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(pattern=r"^[a-z][a-z0-9-]{1,63}$")
    name: str
    description: str = ""
    purpose_class: str
    purposes: list[str]
    source_kinds: list[str] = Field(default_factory=lambda: ["session"])
    output_kinds: list[str] = Field(default_factory=list)
    audience: list[str] | None = Field(None, description="At most its class's audience; omitted means all of it.")
    operators: list[str] = Field(default_factory=list, description="The agents that may run it, by slug.")
    entry: str = Field("", description="One plugin command, `/<plugin>:<skill> [args]`.")
    enabled: bool = False
    scope: Literal["full", "conversation", "userinput", "opening"] = "full"


class CapabilityPatch(StrictModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    purposes: list[str] | None = None
    source_kinds: list[str] | None = None
    output_kinds: list[str] | None = None
    audience: list[str] | None = Field(None, description="May only narrow what the class allows.")
    operators: list[str] | None = Field(None, description="Every agent that may run it, by slug (replaces the set).")
    entry: str | None = None
    enabled: bool | None = None
    scope: Literal["full", "conversation", "userinput", "opening"] | None = Field(
        None, description="May only narrow: full, conversation, userinput, opening.")


class ReportingLineOut(StrictModel):
    person_id: int
    person: str
    manager_id: int
    manager: str
    since: dt.datetime


class ReportingLineIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    person: str = Field(description="The person's email; a member of the workspace.")
    manager: str = Field(description="Their manager's email; a member of the workspace.")


class BrainOutputSession(StrictModel):
    session_id: uuid.UUID
    workspace: str
    title: str = Field(description="Scrubbed of secrets.")


class BrainOutputSourceSession(BrainOutputSession):
    source: int = Field(description="The source id its body's evidence names (`evidence[].source`).")


class BrainOutputAgent(StrictModel):
    slug: str
    name: str


class BrainOutputAskable(BrainOutputAgent):
    workspace: str


class BrainOutputCheckPlan(StrictModel):
    label: str = Field(description="The words on the button.")
    what_happens: str = Field(description="Exactly what asking does.")
    brief: str = Field(description="The message the agent gets, word for word.")


class BrainOutputFixPlanOut(StrictModel):
    agents: list[BrainOutputAskable] = Field(
        default_factory=list, description="The agents you may ask: the learner's operator first, then every agent of "
        "the finding's organisation that would answer you whole.")
    agent: BrainOutputAgent | None = Field(None, description="Who this plan asks: the agent you named, else the "
                                           "learner's operator, if it has one.")
    check: BrainOutputCheckPlan | None = Field(None, description="Asking the same agent only whether it is already "
                                               "fixed: it changes nothing but the finding, when it is.")
    talk: BrainOutputCheckPlan | None = Field(None, description="Talking it over with the same agent: it answers and "
                                              "starts nothing until you ask it there.")
    label: str = Field("", description="The words on the button.")
    what_happens: str = Field(description="Exactly what asking does, in one or two sentences.")
    brief: str = Field("", description="The message the agent gets, word for word.")
    continues: bool = Field(False, description="You already have a conversation with this agent about it: "
                            "asking continues it.")
    question: str = Field("", description="The yes-or-no question asking for the fix answers yes to, if it puts one: "
                          "send it back as `answers`.")


class BrainOutputFixIn(StrictModel):
    agent: str = Field("", description="The slug of the agent to ask, one of the plan's `agents`. Left out, the "
                       "learner's operator.")
    purpose: Literal["fix", "check", "talk"] = Field("fix", description="`fix` it, only `check` whether it is already "
                                                     "fixed, or `talk` it over, which starts no work.")
    answers: str = Field("", max_length=400, description="With `fix`: the question you are saying yes to, exactly as "
                         "the plan gave it. Refused (409) if the finding asks something else by now. Left out of one "
                         "that asks, the agent is told the question is still open.")
    note: str = Field("", max_length=2000, description="Anything you want to tell the agent, in your own words: added "
                      "to the brief as yours.")


class BrainFixRef(StrictModel):
    kind: str = Field(description="pr | commit | task | test | link: what kind of reference it is.")
    url: str = Field(description="Where it is: the pull request, commit or link, a task's page "
                     "(`/w/<ws>/tasks/<key>`), or a test's file on its repository's default branch (the test id, "
                     "when one was named, after `#`).")


class BrainOutputTask(StrictModel):
    key: str
    url: str = Field(description="The task's page (`/w/<ws>/tasks/<key>`).")
    status: str
    category: str = Field(
        description="backlog | unstarted | started | completed | canceled | triage: where that status stands.")


class BrainConcern(StrictModel):
    type: str = Field(description="project | skill | agent | repo | area")
    object: str = Field(description="As `body.facts` names it, to say it again when you restate the output.")
    name: str
    url: str = Field("", description="Its page, for a project and for the specialty a skill belongs to.")


class BrainTookIn(StrictModel):
    id: int
    learner: str = Field(description="The learner that found it.")
    title: str
    by_itself: bool = Field(description="canopy merged it, not a person.")
    may_split: bool = Field(False, description="Whether you may take it out again.")


class BrainLookAlike(StrictModel):
    id: int
    learner: str = Field(description="The slug of the learning feature that found it.")
    title: str
    may_merge: bool = Field(description="Whether you may merge it into this one, or say they are different.")


class BrainFixProof(StrictModel):
    how: Literal["prevents", "catches", "corrects", "stopped"] = Field(description="How the fix stops the problem "
                                                                       "(`apps/brain/proof.py`).")
    checked: str = Field(description="What was repeated to see it stopped, and what happened.")


class BrainOutcomeWindow(StrictModel):
    bad: int = Field(description="Failed or lost runs, or MCP calls that came back an error; for an area metric, its "
                     "sum over the window's whole weeks.")
    total: int = Field(description="Finished runs, or MCP calls; for an area metric, the whole weeks counted (its "
                       "requests, for errors as a share of them).")
    rate: float | None = Field(None, description="bad / total, or null with none: for an area metric, its mean per "
                               "week (or its error rate).")
    start: dt.date = Field(description="Its first UTC day.")
    end: dt.date = Field(description="The UTC day after its last.")


class BrainOutcomeOut(StrictModel):
    """Whether the number a done finding names moved after its fix (`apps/brain/outcomes.py`)."""
    signal: str = Field(description="agent_failed_runs:<agent>, mcp_tool_errors:<tool, or prefix*> or "
                        "area_metric:<product>/<area>:<metric>.")
    derived: bool = Field(False, description="Read from `fix_belongs.agent`, as the finding names no outcome_signal.")
    before: BrainOutcomeWindow = Field(description="The 14 days before the day it was marked done.")
    after: BrainOutcomeWindow = Field(description="The 14 days starting the day after it was marked done.")
    verdict: str = Field(description="improved | no_change | worse | too_few (under 20 in a window) | waiting (the "
                         "after window has not ended): a two-proportion z-test at the 5% level.")


class BrainRecord(StrictModel):
    held: int
    checked: int


class BrainOutputList(StrictModel):
    object: str = Field(description="`project:<id>`, `product:<slug>` or `agent:<slug>`.")
    workspace: str
    name: str
    url: str


class BrainOutputPlace(StrictModel):
    type: str = Field(description="area | repo | project | agent | skill")
    object: str
    name: str
    url: str = ""
    list: BrainOutputList | None = Field(None, description="The thing on whose list the finding is, because it has to "
                                         "change: a project, a product or an agent. Null: it stays with whoever it is about.")
    said: bool = Field(False, description="Somebody said so (`set_output_home`), rather than the run.")


class BrainOutputHomeIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    fix_in: str = Field("", max_length=300, description="What has to change: `area:<product>/<area>`, `repo:<name>`, "
                        "`project:<id>`, `agent:<slug>` or `skill:<specialty id>/<skill>`; \"\" when whoever it is about "
                        "fixes it themselves.")
    why: str = Field("", max_length=500)


class BrainOutputElsewhere(StrictModel):
    id: int
    title: str
    about: str


class BrainOutputOpened(StrictModel):
    by_a_person: bool = Field(description="Whether any person has opened it on a page. Agents never count.")
    since: dt.datetime = Field(description="Kept from here on: what happened before is not known.")


class BrainOutputOut(StrictModel):
    id: int
    learner: str = Field(description="The slug of the learning feature that produced it.")
    kind: str
    workspace: str
    subject_type: str
    subject: str
    title: str
    body: dict
    state: str = Field(description="active | stale (a source it came from was removed).")
    status: str = Field("open", description="open | accepted | dismissed | done: where it stands with the people who "
                        "act on it. done says a fix went out; `after` says whether the problem stopped.")
    status_at: dt.datetime | None = None
    status_by: str = Field("", description="Who set its status.")
    status_why: str = Field("", description="Why, in their words, if they said. Its learner's next runs are told it.")
    key: str = Field("", description="What makes a repeat the same thing: a repeat folds into an open or accepted one.")
    seen: int = Field(1, description="How many emits folded into it, the first included.")
    last_seen_at: dt.datetime | None = Field(None, description="When a learning run last read of it, which may be long "
                                             "after it happened (`happened_at`).")
    happened_at: dt.datetime | None = Field(None, description="When it last happened: the time of the message its "
                                            "evidence quotes (the first quoted in a session, the latest across "
                                            "sessions). Null when it quotes none still stored.")
    faded: bool = Field(False, description="Open or accepted, but no run re-saw it within its target's fade window: "
                        "listed below the fresh ones and not shown to runs; setting it open or accepted keeps it.")
    checked_at: dt.datetime | None = Field(None, description="When somebody last set its status or said it again.")
    person_said_at: dt.datetime | None = Field(None, description="When a person last set its status themselves. Null: "
                                               "only agents and learning runs have ever acted on it, or it is about a person.")
    opened: BrainOutputOpened | None = Field(None, description="Whether people look at it. With `by_a_person` false and no "
                                             "`person_said_at`, nobody has shown any interest in it: an agent does "
                                             "not take its question to a person, it settles it or leaves it. Null for "
                                             "one about a person.")
    recheck_due: bool = Field(False, description="Open or accepted, and a month since it last happened or was last "
                              "checked, whichever is later: it may be fixed or overtaken by now, so look before "
                              "acting on it.")
    merged_into: int | None = Field(None, description="For a `duplicate`: the output it was merged into.")
    recurs_of: int | None = Field(None, description="The `done` finding this one repeats: it came back after it was "
                                  "acted on.")
    came_back: bool = Field(False, description="It repeats a finding already done (`recurs_of`).")
    sessions_seen: int = Field(0, description="Distinct sessions across everything it cites, every repeat included "
                               "(those you do not read counted too).")
    people_seen: int = Field(0, description="Distinct people in those sessions: a count only.")
    breadth: str = Field("", description="For a system finding: `single session` (seen in one) or `pattern` (two or "
                         "more).")
    sightings: list[str] = Field(default_factory=list, description="When it was seen, oldest first (ISO times).")
    judgment: dict = Field(default_factory=dict, description="A finding's {confidence, basis, stakes, route, question, "
                           "prediction {claim, check_by, confidence} or null once marked, scored [{claim, held, why, "
                           "at}], link}.")
    question_out_of_date: bool = Field(False, description="Its `judgment.question` was asked of other words than it "
                                       "has now, so it may be settled by now and is put to nobody. A learning run that "
                                       "repeats it with a judgment, or `/restate`, asks it again.")
    sure_now: float | None = Field(None, description="How sure to be of it today, 0 to 1: the stated confidence, "
                                   "halved every 10 days since it last happened or was last checked, whichever is "
                                   "later. Null when unrated or closed.")
    needs: str = Field("", description="What it needs next (`apps/brain/needs.py`). answer: a person's yes or no to "
                       "its question. start: nothing to choose; an agent can do it once asked. working: someone took it "
                       "up. watch: a fix went out, too soon to say the problem stopped. wait: too little to act on yet, or its question "
                       "is out of date. "
                       "read: an update or page, nothing to fix. closed: it stopped, or was dismissed.")
    impact: str = Field("medium", description="How much it matters, its severity and stakes together: high, medium or low.")
    rank: float = Field(0, description="Its impact, times how sure to be of it today (`sure_now`); higher is first.")
    about: str = Field("", description="The name of the project, learning group or agent it is about; empty for canopy "
                       "as a whole.")
    fix_in: BrainOutputPlace | None = Field(None, description="The one thing that has to change to fix it, when that is "
                                            "not what it is about. Null when it is, or nobody has said.")
    also_found: list[BrainOutputElsewhere] = Field(default_factory=list, description="Open findings about something else "
                                                   "that look like the same problem with the same fix, of those you read. "
                                                   "They are not merged: other people read them.")
    concerns: list[BrainConcern] = Field(default_factory=list, description="What else it is about, of what you read: "
                                         "projects, agents, repos, product areas, a specialty's skills.")
    looks_like: list[BrainLookAlike] = Field(default_factory=list, description="Open findings another learner made that "
                                             "look like the same problem. Merge one into this (`/merge`) or say they "
                                             "differ (`/apart`). Most repeats merge by themselves; these could "
                                             "not.")
    took_in: list[BrainTookIn] = Field(default_factory=list, description="Findings merged into this one as the same "
                                       "problem. Take one out again with `/apart`.")
    may_set_status: bool = Field(False, description="Whether you may change its status, or restate it.")
    sent_to_fix: bool = Field(False, description="You are the agent sent to fix it, in this turn: you may set it `done` "
                              "with its proof, and nothing else; when a schedule sent you to check its fix, also `open` "
                              "with `why`. `body.evidence` then holds only quotes from sessions "
                              "you may read, and `body.evidence_withheld` counts the rest.")
    fixer: BrainOutputAgent | None = Field(None, description="The agent asked unless you choose another: its "
                                           "learner's operator.")
    may_request_fix: bool = Field(False, description="Whether you may ask an agent to fix or check it (`/fix`): the "
                              "person themselves, who may set its status.")
    fix_session: str | None = Field(None, description="The address of the newest conversation asking an agent about it "
                                     "(`/fix`) that you read, if any.")
    fix_agent: BrainOutputAgent | None = Field(None, description="The agent that conversation is with.")
    task: BrainOutputTask | None = Field(None, description="The task of its project it became (`/task`), while it is "
                                         "still that project's.")
    may_add_task: bool = Field(False, description="Whether you may put it on its project's task list (`/task`).")
    fix_refs: list[BrainFixRef] = Field(default_factory=list, description="What fixed it, as given when it was marked "
                                        "done or added after (`/refs`): pull requests, commits, tasks, regression "
                                        "tests, links.")
    fix_proof: BrainFixProof | None = Field(None, description="How that stops the problem, and what was tried.")
    reason_before: str = Field("", description="The `status_why` that stood before it was set done, which `done` replaced.")
    reopened_why: str = Field("", description="Why an earlier fix did not hold, as last said when it was set back from "
                                              "`done`: what the next fix has to do differently.")
    tried: list[BrainFixRef] = Field(default_factory=list, description="For an open or accepted finding fixed before (it "
                                     "was reopened, or repeats a done one): what those fixes were. The next one "
                                     "should be different.")
    outcome: BrainOutcomeOut | None = Field(None, description="For a done finding with an outcome signal (its "
                                            "`body.outcome_signal`, else its `fix_belongs.agent`'s failed runs): "
                                            "whether that number moved after the fix.")
    after: str = Field("", description="For a done finding, what happened since: came_back (seen again, or a later "
                       "check found it still there), watching (done less than two weeks ago: a fix went out) or quiet "
                       "(it stopped).")
    record: BrainRecord | None = Field(None, description="Of the predictions its learner made as sure as this and "
                                       "checked since, how many held; null while too few were checked.")
    created_at: dt.datetime
    sessions: list[BrainOutputSession] = Field(default_factory=list,
                                               description="The sessions it cites that you read yourself.")
    hidden_sessions: int = Field(0, description="The sessions it cites that you do not read: a count only.")
    source_sessions: list[BrainOutputSourceSession] = Field(
        default_factory=list, description="Which of `sessions` each cited source is, by source id, so a quote in its "
        "evidence links to its session. Only sessions you read yourself; a source not listed is one you do not read.")


class BrainOutputFixOut(StrictModel):
    output: BrainOutputOut
    session_id: str
    session_url: str
    turn_id: str | None = None


class BrainReadMessage(StrictModel):
    index: int
    role: str
    text: str
    author: dict | None = Field(None, description="Who wrote a person's line: user_id or contact_id, and name.")
    tool: dict | None = Field(None, description="On a tool call or its result: the tool's name.")
    error: bool = Field(False, description="A tool result that came back as an error (kept longer when clipped).")
    clipped: int | None = Field(None, description="Set when `text` is the head of a longer row: its full length. "
                                "`brain_read` with `source`, `index` = this row's index - 1 and `whole` serves it whole.")


class BrainReadTriage(StrictModel):
    score: int
    reason: str


class BrainReadProvenance(StrictModel):
    """How the session went, from its turns (`canopy_sessions.provenance`): counts and modes, no words."""
    first_turn_mode: str = Field(description="The mode its first claimed turn ran in: `auto`, `manual` or empty.")
    started_on_its_own: bool = Field(description="Started without a person asking: auto, not a person's chat.")
    first_turn_completed_without_person: bool = Field(
        description="Started on its own and that first turn finished done, no person in it.")
    person_turns_after: int = Field(description="Turns a person asked for themselves after the first.")
    follow_ups_after_questions: int = Field(description="Of those, how many answered a turn that handed back `asks`.")
    scope_extensions: int = Field(description="Of those, how many came after a turn handed back `finished`: more "
                                  "work asked for once the agent said it was done.")
    faults: int = Field(default=0, description="Turns that were faults the fleet owned: failed or lost, or named by "
                        "a failure investigation (a stall, a message never picked up, a stop mid-work).")


class BrainReadNamed(StrictModel):
    object: str = Field(description="What to put as `object` in `body.facts`: `project:<id>` or `skill:<specialty id>/<skill>`.")
    name: str


class BrainReadSource(StrictModel):
    source: int
    kind: str
    workspace: str
    title: str
    started_at: dt.datetime
    messages: list[BrainReadMessage]
    truncated: bool = Field(description="More of this source comes in the next call (`next_index`).")
    next_index: int | None = None
    read_before: int | None = Field(None, description="Set when this session was learned from before and has grown "
                                    "since: only the rows after this one are served (what is new).")
    repeats: int = Field(0, description="Rows left out of this page because the session stores them twice and the "
                         "first copy comes earlier. With no `messages`, all that was new here was such copies: "
                         "nothing is missing and there is nothing to report.")
    directives: list[str] = Field(description="Words the people in this source asked every reader to be shown.")
    projects: list[str] = Field(default_factory=list, description="In a joint run, which of its projects this session "
                                "is tied to, by handle.")
    may_name: list[BrainReadNamed] = Field(default_factory=list, description="What a finding from this session may name "
                                           "in `body.facts` as also about: the projects it is firmly tied to, and the "
                                           "skills of a specialty it loaded.")
    touched: list[BrainReadNamed] = Field(
        default_factory=list, description="For a run that asks several learners' questions: everything canopy knows the "
        "session worked with (its agent, the products it opened pull requests in, its projects, the skills it loaded).")
    triage: BrainReadTriage | None = Field(None, description="Why it was served when it was: its triage verdict.")
    whole: bool = Field(False, description="Rows served whole (`whole`), for a closer look at a source already read.")
    provenance: BrainReadProvenance | None = Field(None, description="How the session went: who started it, in "
                                                   "what mode, and what its person did after.")


class BrainRunBudgetLeft(StrictModel):
    max_sources_per_run: int = 0
    max_outputs_per_run: int = 0
    sources_left: int
    outputs_left: int
    stopped: str = Field("", description="`sources` when this run's budget of sessions ended the reading, `caller` when "
                         "the run asked with `limit` 0 to stop before `done` (that ask counts its last page as read).")


class BrainReadOut(StrictModel):
    run: int
    learner: str
    purpose: str
    subject_type: str
    subject: str
    sources: list[BrainReadSource]
    view: str = Field("full", description="How much of each session is served: the feature's scope.")
    next_after: int = Field(description="Pass this back as `after` to read on (with `next_index` when set).")
    next_index: int | None = Field(None, description="When set, pass it as `index` with `next_after`: the rest "
                                   "of a source too large for one call.")
    done: bool = Field(description="Nothing more is due for this run. It only comes on an answer that serves "
                       "nothing: asking past the last page is what shows the last page arrived.")
    project: dict | None = Field(None, description="For a project judge: its outcome and open tasks.")
    revoked: list[int] = Field(default_factory=list, description="Sources removed since this learner learned from "
                               "them: what came from them is withdrawn; do not rely on or rebuild it. Told once.")
    unconfirmed: list[int] = Field(default_factory=list, description="Sources served earlier in this run that it has "
                                   "not shown to have arrived: they do not count as read. For each, pass back the "
                                   "`next_after` (and `next_index`) its answer gave, with `limit` 0, or name it as "
                                   "`source` to be served it again.")
    budget: BrainRunBudgetLeft | None = Field(None, description="What this run may still read and write; when "
                                              "`stopped` is set the run's budget ended the reading.")


class BrainPredictionIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    claim: str = Field(min_length=10, max_length=400, description="What will be plainly true by `check_by` if this "
                       "finding is right (or its fix works), checkable from sessions, code or logs.")
    check_by: dt.date = Field(description="The day it can be checked: after today, within 90 days.")


class BrainJudgmentIn(StrictModel):
    """How sure, what is at stake, what happens next, and a claim to check later (`brain.judgment`)."""

    model_config = ConfigDict(extra="forbid")

    confidence: float = Field(ge=0, le=1, description="How likely it is that this is real and worth acting on. It is "
                              "checked: what you call 0.9 should come true nine times in ten.")
    basis: str = Field(min_length=5, max_length=600, description="What the confidence rests on: seen how often, "
                       "confirmed where, and what is inferred.")
    stakes: Literal["low", "high"] = Field(description="high: security, who may see or do what, money, sends outside, "
                                           "or hard to undo.")
    route: Literal["act", "digest", "hold", "owner"] = Field(
        description="The next step. act: an agent ships the fix itself (never with high stakes). digest: tell people in "
        "the next summary. hold: wait to see it again. owner: only a person can decide, asked as `question`.")
    question: str = Field("", max_length=400, description="With `owner`: the one decision, as a question a yes or no "
                          "answers, with what you recommend, in everyday words: it is shown on their Home.")
    stricter: str = Field("", max_length=300, description="High stakes only, when the whole fix just makes something "
                          "stricter: what it then refuses, hides, narrows or records. It lets an agent ship it with nobody "
                          "asked. Leave it empty when any part gives somebody access, spends money, changes consent, "
                          "sends to people, deletes data, or takes away what people use today.")
    prediction: BrainPredictionIn
    link: str = Field("", max_length=500, description="The PR or task acting on it, if there is one: its full "
                      "https:// address. Sent by the run that just emitted the finding, a new link is added and its words stay.")

    @model_validator(mode="after")
    def _fits(self):
        if self.route == "act" and self.stakes == "high":
            raise ValueError("high stakes are never routed to act: a person decides (owner) or it waits")
        if self.route == "owner" and not self.question.strip():
            raise ValueError("route owner needs its question: the one decision, answerable yes or no")
        if self.stricter.strip() and (self.stakes != "high" or self.route == "owner"):
            raise ValueError("stricter is for a high-stakes finding that leaves nothing to a person's choice")
        if self.link and not self.link.startswith("https://"):
            raise ValueError("link is a full https:// address, not a path: write the site in front of it")
        return self


class BrainMarkIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    output: int = Field(description="The finding whose prediction it is (`predictions_due`).")
    held: bool = Field(description="Did what it claimed come true?")
    why: str = Field(min_length=5, max_length=600, description="What showed it, in a sentence.")
    sources: list[int] = Field(default_factory=list, max_length=20, description="Not held: the sources of this run where you "
                               "saw it. When all of them began before the fix was in, canopy counts nothing against the "
                               "fix and asks again later; needed with `before_fix`.")
    because: Literal["weak_fix", "less_often", "wrong_cause", "no_fix", "not_a_problem", "bad_claim", "other_problem", "before_fix",
                     "seen_working", "code_only", "not_met"] = Field(description=(
        "Not held, one of: `weak_fix` (right problem and cause, but the fix does not stop it or covers part), `less_often` (it still "
        "happens, but plainly less than before the fix), `wrong_cause` "
        "(the fix worked on the wrong thing), `no_fix` (nothing was live to stop it), `not_a_problem` (it was meant to work "
        "that way), `bad_claim` (the claim tests something else than the fix), `other_problem` (what you saw is a different "
        "one), `before_fix` (what you saw is from before the fix was live). Held, one of: `seen_working` (the situation came "
        "up and went right), `code_only` (you read it in the code), `not_met` (it did not come up)."))


class BrainLinkIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    output: int = Field(description="The finding, by the id `brain_emit` answered (also in `open_findings`).")
    link: str = Field(max_length=500, pattern=r"^https://\S+$", description="The PR or task on it: its full https:// "
                      "address.")


class BrainLinkOut(StrictModel):
    id: int
    link: str


class BrainMarkOut(StrictModel):
    id: int
    held: bool
    counted: bool = Field(description="False when all you named is from before the fix was in: nothing is counted against "
                          "the fix, and the claim is due again later.")


class BrainRestatedJudgmentIn(BrainJudgmentIn):
    prediction: BrainPredictionIn | None = Field(
        None, description="A new claim to check. Left out, the one already waiting stays exactly as it was made, its "
        "own confidence included, so how often learning is right is still measured on what it said then.")


class BrainRestateIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    judgment: BrainRestatedJudgmentIn
    title: str = Field("", max_length=300, description="New words for its title; blank keeps it.")
    body: dict = Field(default_factory=dict, description="Body fields to replace (a null removes one). Not its evidence "
                       "or what was merged into it.")


class BrainEmitIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(description="One of the output kinds this run's feature declares.")
    title: str = ""
    body: dict
    sources: list[int] = Field(description="The `source` ids this output came from; each must have been read in this run.")
    key: str = Field("", max_length=200, description="A short stable slug naming WHAT this is (e.g. "
                     "`canopy-web:friction:mcp-422-shape`): an output of the same kind and key, still open or accepted, "
                     "for the same subject and workspace, takes this one in as a repeat instead of a new output. "
                     "Reuse the key of an open finding in your run context when it is the same problem.")
    same_as: int | None = Field(None, description="The id of an open finding in your run context this one is the same "
                                "problem as: it folds into that one (more evidence, `seen` + 1) whatever its key.")
    fix_in: str = Field("", max_length=300, description="The one thing that has to change to fix this, when that is not "
                        "the run's own subject: an `object` from `brain_places` or a session's `may_name`. It goes on the "
                        "list of that thing, and the run's subject is told it is being handled there. Leave it "
                        "out when none is right or you cannot tell.")
    lane: str = Field("", max_length=100, description="Whose finding it is, for a run whose context lists `lanes`: one of "
                      "those, and then required. Leave it out otherwise.")
    judgment: BrainJudgmentIn | None = Field(None, description="Required for a `finding`: how sure you are, the stakes, "
                                             "the next step and a prediction a later run marks. Send it too with a repeat "
                                             "of any kind that `asks` a question: without it, new words leave that "
                                             "question out of date and it is put to nobody.")


class BrainPlacesIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    about: str = Field(max_length=1000, description="What has to change, in your own words: the part of the product, the "
                       "page, the tool, the instruction.")
    within: str = Field("", max_length=64, description="A product's slug, to list all its parts.")


class BrainPlace(StrictModel):
    object: str = Field(description="What to put in `fix_in`.")
    type: str = Field(description="area | repo (a whole product) | project | agent | skill")
    name: str
    about: str = ""


class BrainPlacesOut(StrictModel):
    places: list[BrainPlace] = Field(description="Most likely first; empty when nothing canopy knows of is like it.")


class BrainReportIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    kind: str = Field(description="`read` (an answer did not reach you, a read was refused), `tool` (a tool or rail "
                      "was in the way), `budget` or `other`.")
    detail: str = Field(max_length=500, description="What stopped the run, in a line: about the run, never what a "
                        "session said. Scrubbed.")
    sources: list[int] = Field(default_factory=list, description="The sources it concerns, by id, if any.")
    fixed_by: str = Field("", max_length=300, description="The address of the open GitHub pull request that already fixes "
                          "it, if you know one. While it is open, no agent is sent to look into this again.")


class BrainRunProblem(StrictModel):
    kind: str
    detail: str
    sources: list[int] = Field(default_factory=list)


class BrainReportOut(StrictModel):
    run: int
    problems: int = Field(description="How many problems the run has reported so far.")


class BrainEmitOut(StrictModel):
    id: int
    state: str
    folded: bool = Field(False, description="It was a repeat, folded into an existing output (`id`).")
    status: str = Field("", description="Where the output stands: `dismissed` when this repeat folded into a finding "
                        "the people dismissed lately (it stays dismissed: do not raise it again unless something "
                        "changed), `done` when it folded into a finished one because all it quotes is from before that.")
    recurs_of: int | None = Field(None, description="A new output that repeats a finding already `done`: that one's "
                                  "id (it came back after it was acted on).")


class DisclosureDayOut(StrictModel):
    day: dt.date
    learner: str = Field(description="Which learner read.")
    reads: int
    sources: int = Field(description="How many of your sessions those reads covered.")


class RemovedSessionOut(StrictModel):
    session_id: uuid.UUID
    title: str = ""
    workspace: str = Field("", description="The session's workspace, for a link to its page.")


class ProjectSessionOut(StrictModel):
    session_id: uuid.UUID
    title: str
    workspace: str
    tier: str = Field(description="core | adjacent | candidate.")
    how: str = Field(description="dispatched | signals | judged | declared.")
    confidence: float | None = None
    started_at: dt.datetime
    yours: bool = Field(False, description="You are in it, so you may say whether it belongs to the project.")


# ---- the relations graph ----------------------------------------------------------------------------------

class GraphNodeOut(StrictModel):
    """One thing in the graph. `ref` is what its own page is found by: a session's id, a project's handle, a task's
    key, an agent's slug, a person's user id, a workspace's slug, an output's id."""

    id: str
    type: Literal["person", "agent", "session", "project", "task", "workspace", "output"]
    label: str
    workspace: str = Field(description="Where it lives; blank for a person.")
    ref: str
    at: dt.datetime | None = Field(None, description="Its latest activity in the window, when it has one.")
    first: dt.datetime | None = Field(None, description="When it came to be, for a session, a task or an output; null "
                                      "for what is there before its ties (a person, an agent, a project, a workspace).")
    weight: int = Field(description="How many edges it has in this graph.")
    sensitive: bool = Field(False, description="A sensitive session: drawn with no title and nothing derived.")
    status: str = Field("", description="A task's status; an output's kind.")


class GraphEdgeOut(StrictModel):
    source: str
    target: str
    kind: Literal["participates", "started", "ran", "dispatched_from", "linked", "reports_to", "coaches",
                  "derived_from", "about", "within"]
    weight: float = Field(description="Turns, for `ran`, `participates` and `dispatched_from`; else 1.")
    at: dt.datetime | None = Field(None, description="Its latest activity.")
    first: dt.datetime | None = Field(None, description="When it began (its first turn, the day someone joined); null "
                                      "when nothing says, and then it is as old as the newer of its two ends.")
    tier: str = Field("", description="A `linked` edge's tier: core, adjacent, candidate, or rejected (your own call).")
    how: str = Field("", description="A `linked` edge's layer (dispatched, signals, judged, declared); a "
                                     "`reports_to` edge's workspace.")
    proposed: bool = Field(False, description="A link the brain WOULD make (`include=proposed`), stored nowhere.")
    evidence: list[str] = Field(default_factory=list)
    confidence: float | None = None


class GraphTotalsOut(StrictModel):
    nodes: dict[str, int]
    edges: dict[str, int]


class WorkspaceGraphOut(StrictModel):
    days: int
    since: dt.datetime
    workspaces: list[str]
    proposed: bool = Field(description="Whether the brain's would-be links are in it.")
    reporting: bool = Field(description="Whether reporting lines could be drawn: only to a person as themselves, "
                                        "never through MCP.")
    nodes: list[GraphNodeOut]
    edges: list[GraphEdgeOut]
    totals: GraphTotalsOut
    notes: list[str] = Field(description="What a cap left out.")
    truncated: bool


# ---- the /brain page: the brain as it stands ------------------------------------------------------------------

class BrainConsentWorkspace(StrictModel):
    workspace: str
    name: str
    members: int
    agreed_any: int | None = Field(description="Members who agreed to at least one class for this workspace; null "
                                   "when fewer than `small` (hidden, shown as \"<3\").")
    agreed: dict[str, int | None] = Field(description="Per class, members who agreed to it for this workspace; null "
                                          "when fewer than `small`.")
    small: int = Field(description="A count below this is hidden (null), so a small workspace's few are not named "
                                   "by elimination.")


class BrainConsentState(StrictModel):
    mine: list[str] = Field(description="The classes you agreed to.")
    workspaces: list[BrainConsentWorkspace]


class BrainSourceCounts(StrictModel):
    workspace: str
    scope: Literal["workspace", "yours"] = Field(description="`workspace`: every source of it (you hold logs.read "
                                                 "there). `yours`: only sources you are in.")
    open: int
    withdrawn: int
    sealed: dict[str, int] = Field(description="Sealed sources by why, as the last refresh saw them.")


class BrainLinkGroup(StrictModel):
    project: str
    name: str
    workspace: str
    tier: str
    count: int


class BrainLearnerState(StrictModel):
    slug: str
    name: str
    purpose_class: str
    enabled: bool
    scope: str
    operators: list[str] = Field(default_factory=list, description="The agents that may run it that you may see: "
                                 "those of your own organisations.")
    entry: str = Field("", description="The plugin command a run starts with.")
    accountable: str = Field(description="The canopy admin its runs act for, or empty: nobody active.")
    runnable: bool = Field(description="Whether it can be aimed at a target and run at all: a project or system "
                           "learner, never the built-in project readers or a per-person learner.")
    targets: int = Field(0, description="How many targets it has here and below: with none it does not run.")
    configurable: bool = Field(False, description="Whether you may configure it here: you manage this workspace's "
                               "learning. Its operators here and below are yours to set; whether it is on, its entry "
                               "and its scope also need every operator it has to live here or below.")


class LearningReadsChange(StrictModel):
    at: dt.datetime
    by: str = Field(description="Who changed it (their email).")
    before: bool | None = Field(description="The workspace's own setting before: on, off, or null (inherited).")
    after: bool | None = Field(description="Its own setting after.")
    was_on: bool = Field(description="Whether learning reads were in effect before.")
    now_on: bool = Field(description="Whether they are in effect after.")


class LearningReadsOut(StrictModel):
    workspace: str
    on: bool = Field(description="Whether learners may read this workspace's sessions (each still needs everyone's "
                     "consent).")
    own: bool | None = Field(description="This workspace's own setting; null when it inherits.")
    source: str = Field(description="The workspace whose setting decides it, or empty: none does, so off.")
    can_edit: bool = Field(description="Whether you may change it: an owner or admin here or above, as yourself.")
    changes: list[LearningReadsChange] = Field(default_factory=list,
                                               description="Its latest changes, newest first (to those who may edit).")


class LearningReadsIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    on: bool | None = Field(description="On, off, or null to inherit from the nearest workspace above that sets it.")


class LearnerConfigIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    operators: list[str] | None = Field(None, description="The agents of this workspace or below that may run it, by "
                                        "slug; operators elsewhere are kept. Empty: none here.")
    entry: str | None = Field(None, description="One plugin command, `/<plugin>:<skill> [args]`.")
    scope: Literal["full", "conversation", "userinput", "opening"] | None = Field(
        None, description="May only narrow: full, conversation, userinput, opening.")


class BrainRunCounts(StrictModel):
    open: int
    done: int
    failed: int


class BrainCascadeCounts(StrictModel):
    workspace: str
    scope: Literal["workspace", "yours"]
    rederive_open: int = Field(description="Outputs waiting to be derived again after losing a source.")
    revocations_undelivered: int = Field(description="Removals a learner has not been told of yet.")
    removed_recently: int = Field(description="Sessions taken out of learning in the last seven days.")
    outputs_withdrawn_recently: int
    outputs_stale_recently: int


class BrainTargetRun(StrictModel):
    id: int
    state: str
    created_at: dt.datetime


class BrainBudgetToday(StrictModel):
    runs: int
    outputs: int
    tokens: int


class BrainTargetBudget(StrictModel):
    max_sources_per_run: int
    max_outputs_per_run: int
    max_runs_per_day: int
    max_outputs_per_day: int
    max_tokens_per_day: int | None = None
    lookback_days: int | None = Field(None, description="Its runs read only sessions active in this many days.")
    fade_days: int = Field(21, description="An open finding of no known type no run re-saw in this many days is "
                           "faded.")
    fade_days_by_type: dict[str, int] = Field(default_factory=dict, description="This target's own fade windows by "
                                              "finding type, over the defaults.")
    fade_windows: dict[str, int] = Field(default_factory=dict, description="The fade window of each finding type here "
                                         "(its body's `type`, else its `signal`): the defaults with this target's own.")
    dismiss_cooldown_days: int = Field(60, description="A repeat of a finding dismissed this recently folds into it and "
                                       "stays dismissed; after it, a repeat is a new finding.")
    today: BrainBudgetToday


class BrainTargetBudgetIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    max_sources_per_run: int | None = Field(None, ge=1, le=500)
    max_outputs_per_run: int | None = Field(None, ge=1, le=200)
    max_runs_per_day: int | None = Field(None, ge=1, le=48)
    max_outputs_per_day: int | None = Field(None, ge=1, le=1000)
    max_tokens_per_day: int | None = Field(None, ge=1, description="Null leaves it as it is; 0 is refused. Send "
                                           "`clear_tokens` to remove the cap.")
    clear_tokens: bool = False
    lookback_days: int | None = Field(None, ge=1, le=365, description="Read only sessions active in this many days.")
    fade_days: int | None = Field(None, ge=1, le=365, description="Fade an open finding of no known type no run "
                                  "re-saw in this many days.")
    fade_days_by_type: dict[str, int] | None = Field(None, description="Fade windows by finding type (`friction`, "
                                                     "`design`, ...), in days from 1 to 365; it replaces this target's "
                                                     "own map whole, `{}` clears it (the defaults stay).")
    dismiss_cooldown_days: int | None = Field(None, ge=1, le=365, description="How long a dismissed finding takes its "
                                              "repeats in and stays dismissed.")


class BrainOutputApartIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    other: int = Field(description="The id of the finding in `looks_like` or `took_in` that is a different problem.")


class BrainOutputMergeIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    duplicate: int = Field(description="The id of the output that is the same problem: it is folded into this one.")


class BrainUncountIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    session_id: uuid.UUID = Field(description="The session that was counted and is not the problem happening.")
    why: str = Field(min_length=1, max_length=500, description="Why not, in your own words (it only reviewed the "
                     "finding, say). Kept on the finding.")


class BrainSightingLeftOut(StrictModel):
    at: str = Field(description="When it was seen, as in the finding's `sightings`.")
    why: str = Field(description="quotes_another: the run that saw it quoted another session too. may_rest_on_another: "
                     "that run had read another session the finding counts, and which it cited is not known. run_unknown: "
                     "which run saw it is not known.")


class BrainUncountOut(StrictModel):
    output: BrainOutputOut
    changed: bool = Field(description="False when the session was taken out before.")
    dropped: int = Field(description="How many sightings went: those with nothing but this session behind them.")
    left: list[BrainSightingLeftOut] = Field(description="Sightings that involve this session, or may, and stay.")


class BrainOutputStatusIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    status: str = Field(description="open | accepted | dismissed | done")
    refs: list[str] = Field(default_factory=list, max_length=10,
                            description="With `done`: what fixed it, each a pull request or commit URL, another https "
                            "link, a canopy task key, or a regression test as `test:<owner>/<repo>:<path>[::<test "
                            "id>]`. An agent marking a finding done gives at least one.")
    how: Literal["prevents", "catches", "corrects", "stopped"] | None = Field(None, description=(
        "With `done`, needed from an agent: how the fix stops the problem. `prevents`: code, a setting or access makes it "
        "impossible. `catches`: a check or alert sees it and somebody acts on that. `corrects`: an instruction said "
        "something false and now doesn't. `stopped`: nothing was built, it was already fixed or overtaken. A rule that only "
        "asks agents to do better is none of these: leave the finding `accepted`."))
    checked: str | None = Field(None, max_length=1000, description="With `done`, needed from an agent: what you repeated of "
                                "what went wrong, on what is live, and what happened. Not that it merged or tests pass.")
    outcome_signal: str | None = Field(None, description="With `done`: the number the fix should move, put on the finding's "
                                "body: `agent_failed_runs:<agent slug>` or `mcp_tool_errors:<tool, or prefix*>`.")
    worth_knowing: str | None = Field(None, max_length=300, description="With `done`: one line for the people who read the "
                               "finding, about something they should know and need not answer. Shown on it.")
    why: str | None = Field(None, max_length=2000, description="The reason, in the person's own words: why it is not worth "
                            "fixing, say. Shown on the finding and told to its learner's next runs, so it is "
                            "applied to findings like it.")


class BrainOutputRefsIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    refs: list[str] = Field(default_factory=list, max_length=10,
                            description="What fixed it, each a pull request or commit URL, another https link, a "
                            "canopy task key, or a regression test as `test:<owner>/<repo>:<path>[::<test id>]`: added "
                            "to the ones it has. At least one, or an `outcome_signal`.")
    outcome_signal: str | None = Field(None, description="The number the fix should move, put on the finding's body: "
                                "`agent_failed_runs:<agent slug>`, `mcp_tool_errors:<tool, or prefix*>` or "
                                "`area_metric:<product>/<area>:<metric>`.")


class BrainWhyOut(StrictModel):
    session_id: str
    learner: str
    eligible: bool
    reason: str = Field("", description="Why not, as a code (`eligibility.explain`), with no one else named.")
    explanation: str = Field("", description="The same, in words.")


class BrainTargetOut(StrictModel):
    id: int
    learner: str
    workspace: str = Field(description="The workspace it covers, with the ones below it; a project target's own.")
    project: str = Field("", description="A workspace project's handle, or empty for a workspace target.")
    people_only: bool = Field(False, description="Whether only that project's people read what is learned about it.")
    group: str = Field("", description="A learning group's handle, or empty.")
    about: str = Field("", description="What it learns about beyond its place: agent, person (never named), or empty.")
    about_agent: str = Field("", description="The agent it learns about, by slug, or empty.")
    label: str
    schedule_id: int = Field(description="Its schedule: a normal canopy schedule on the operator agent.")
    agent: str = Field(description="The operator agent whose schedules list it.")
    cron: str
    timezone: str
    enabled: bool = Field(description="Whether its schedule is on.")
    created_by: str = Field("", description="Who aimed the learner here.")
    created_at: dt.datetime
    last_run: BrainTargetRun | None = None
    can_manage: bool = Field(False, description="Whether you may run it now or take it away.")
    budget: BrainTargetBudget | None = Field(None, description="Its budget and what it spent today (UTC).")


class ProjectLearningTarget(BrainTargetOut):
    due: int = Field(description="Sessions its next run would read.")
    why_not: str = Field("", description="Why a run of it cannot start now, or empty.")


class ProjectLearningLearner(StrictModel):
    slug: str
    name: str
    enabled: bool
    operators: list[str] = Field(description="The agents that may run it for this project (named on add).")


class ProjectLearningBlocked(StrictModel):
    reason: str
    sessions: int
    explanation: str


class ProjectLearningSessions(StrictModel):
    core: int = Field(description="Sessions tied to the project: what its learning reads.")
    adjacent: int
    candidate: int = Field(description="Weakly tied: what the link judge (`project-link-judge`) rules on.")
    eligible: int = Field(description="Of the core ones, how many everyone in them agreed to.")
    blocked: list[ProjectLearningBlocked] = Field(description="Why the other core ones are not read, by count.")


class ProjectLearningNamesIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    names: list[str] = Field(max_length=20, description="The words the project's work goes by, each 2 to 60 characters.")


class ProjectLearningAudienceIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    people_only: bool = Field(description="True: only its people read what is learned. False: everyone who reads the project.")


class ProjectLearningOut(StrictModel):
    workspace: str
    project: str
    people_only: bool = Field(False, description="Whether only the project's people (its lead, those added to it by "
                              "name and its agents) read what is learned about it and the sessions tied to it.")
    names: list[str] = Field(default_factory=list, description="The words that mark a session as maybe this project's.")
    learning_reads: bool = Field(description="Whether learners may read this workspace's sessions at all.")
    can_manage: bool = Field(description="Whether you may aim a learner at this project.")
    learners: list[ProjectLearningLearner]
    targets: list[ProjectLearningTarget] = Field(description="Its own targets, and those of the learning groups it is in.")
    sessions: ProjectLearningSessions


class LearningGroupIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    projects: list[str] = Field(max_length=20, description="The handles of two or more workspace projects there.")
    about: str = Field("", max_length=2000, description="What to look for across them; its runs are told it.")
    handle: str = Field("", max_length=60, description="How it is named in calls; empty: made from the name.")


class LearningGroupPatch(StrictModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(None, min_length=1, max_length=200)
    about: str | None = Field(None, max_length=2000)
    projects: list[str] | None = Field(None, max_length=20, description="The whole list, when it changes.")


class LearningGroupProjectOut(StrictModel):
    handle: str
    name: str
    read: bool = Field(description="Whether its runs read this project now: an active project everyone there reads.")


class LearningGroupOut(StrictModel):
    workspace: str
    handle: str
    name: str
    about: str
    projects: list[LearningGroupProjectOut]
    can_manage: bool = Field(description="Whether you may change it, aim a learner at it and run it.")
    targets: list[ProjectLearningTarget]


class BrainFlagOut(StrictModel):
    id: int
    kind: str = Field(description="`app_label.model` of a row canopy holds, or `github.pull`, `github.issue`, `link`.")
    ref: str = Field(description="The row's id, or the URL.")
    workspace: str
    run: int
    learner: str
    owner: str = Field("", description="Whom it is raised to: the person the run answered to.")
    reason: str
    changed_at: dt.datetime | None = None
    acknowledged: bool = False


class BrainStateOut(StrictModel):
    learning_reads: LearningReadsOut | None = Field(None, description="\"Learning reads\" of the pinned workspace; "
                                                    "null when the read is not pinned.")
    workspace: str = Field("", description="The workspace the read is pinned to; it covers the ones below it too.")
    can_manage: bool = Field(False, description="Whether you manage learning here (its owners and admins, an "
                             "ancestor's, or a canopy admin): its findings, Run now, its learners and Learning reads.")
    workspaces: list[str]
    admin_workspaces: list[str] = Field(description="Where you see workspace-wide counts.")
    canopy_admin: bool
    consent: BrainConsentState
    sources: list[BrainSourceCounts]
    links: list[BrainLinkGroup] = Field(description="Stored links of sessions you read, by project and tier.")
    learners: list[BrainLearnerState]
    targets: list[BrainTargetOut] = Field(default_factory=list, description="Where learners run, here and below.")
    flags: list[BrainFlagOut] = Field(default_factory=list, description="What a learning run made that a removal "
                                      "could not undo, to its owner and the workspace's managers, newest first.")
    runs: BrainRunCounts
    cascade: list[BrainCascadeCounts]


class BrainStoredLink(StrictModel):
    id: int
    project: str
    name: str
    workspace: str
    tier: str
    how: str
    confidence: float | None = None
    evidence: list[str]
    session_id: uuid.UUID
    title: str
    started_at: dt.datetime


class BrainLinkPageOut(StrictModel):
    links: list[BrainStoredLink]
    next_before: int = Field(description="Pass this as `before` for the next page.")
    done: bool


class BrainRunSession(StrictModel):
    session_id: uuid.UUID
    workspace: str
    title: str
    triage_score: int | None = Field(None, description="The triage score it was read under (none: read before triage).")
    triage_reason: str = ""


class BrainRunContextGroup(StrictModel):
    handle: str
    name: str
    about: str = Field("", description="What its people want looked for across its projects.")
    projects: list[str] = Field(description="The projects whose sessions the run reads, by handle: emit what spans them.")


class BrainRunContextTarget(StrictModel):
    id: int
    kind: str = Field(description="workspace | project | group | agent | person")
    workspace: str
    project: str = ""
    agent: str = Field("", description="The agent it learns about, by slug, for an agent target.")
    group: BrainRunContextGroup | None = Field(None, description="The learning group it reads, for a group target.")
    schedule_id: int


class BrainRunContextPerson(StrictModel):
    email: str
    name: str = ""


class BrainRunContextLane(StrictModel):
    lane: str = Field(description="What to put in `brain_emit`'s `lane`.")
    learner: str
    purpose: str
    subject_type: str
    subject: str = ""
    name: str = Field("", description="The project's name, or the workspace.")
    output_kinds: list[str] = Field(default_factory=list)


class BrainRunContextFinding(StrictModel):
    id: int
    lane: str = Field("", description="The lane it is in, for a run with several.")
    kind: str
    key: str = ""
    title: str = ""
    seen: int = 1
    last_seen_at: str = Field("", description="ISO time a run last saw it.")
    asks: str = Field("", description="The question it puts to a person, if any: a repeat in new words needs its "
                      "`judgment`, or the question is out of date and put to nobody.")
    question_out_of_date: bool = Field(False, description="`asks` is older than its words: nobody is asked it until a "
                                       "`judgment` comes with a repeat.")
    why: str = Field("", description="What the people it is for said of it when they set where it stands, in their words.")


class BrainRunContextDismissed(StrictModel):
    id: int
    lane: str = Field("", description="The lane it is in, for a run with several.")
    kind: str
    key: str
    title: str = ""
    dismissed_at: str = Field("", description="ISO time it was dismissed.")
    why: str = Field("", description="What the people it is for said of it when they set where it stands, in their words.")


class BrainRunContextOther(StrictModel):
    id: int
    lane: str = Field("", description="The lane it is in, for a run with several.")
    learner: str
    kind: str
    title: str = ""


class BrainRunContextPrediction(StrictModel):
    id: int
    lane: str = Field("", description="The lane it is in, for a run with several.")
    title: str = ""
    status: str = ""
    claim: str
    check_by: str


class BrainRunContextTriage(StrictModel):
    source: int
    score: int
    reason: str = Field("", description="What made the score, in counts: never a word of the session.")


class BrainRunContext(StrictModel):
    """What a learning run's turn is told about itself (`brain.context`): in its first prompt and as `brain_run` in
    its caller envelope. Ids and names, never a word of a session. `version` changes only when a field's meaning does."""

    version: int
    run: int
    state: str
    learner: str
    learner_name: str
    purpose_class: str
    purpose: str
    mode: str = Field("", description="How it reads (`brain.modes`): system, project, team, judge, patterns, person, general.")
    lanes: list[BrainRunContextLane] = Field(
        default_factory=list, description="For a run that asks several learners' questions: each it may ask of every session "
        "it is served. Every output names one. Empty for a run that asks its own learner's.")
    entry: str = ""
    output_kinds: list[str] = Field(default_factory=list)
    subject_type: str
    subject: str = ""
    scope: str = ""
    target: BrainRunContextTarget | None = None
    accountable: BrainRunContextPerson | None = None
    sessions_due: int
    source_ids_due: list[int] = Field(default_factory=list, description="Best first (`triage`).")
    triage: list[BrainRunContextTriage] = Field(
        default_factory=list, description="The first due sessions' triage verdicts, best first: what `brain_read` "
        "serves next. It orders, never filters: every due session can be read (`brain_read` `source`).")
    lookback_days: int | None = Field(None, description="Only sessions active in this many days are due (none: no "
                                      "window).")
    open_findings_total: int = 0
    open_findings: list[BrainRunContextFinding] = Field(
        default_factory=list, description="The open findings this learner holds for the subject and workspace, most "
        "recently seen first and capped: reuse one's key (or name it by `same_as`) when a finding is the same problem.")
    dismissed_findings_total: int = 0
    dismissed_findings: list[BrainRunContextDismissed] = Field(
        default_factory=list, description="The findings dismissed lately (within the cooldown), most recently dismissed "
        "first and capped: do not raise one again unless something changed; a repeat of its key folds into it and "
        "stays dismissed.")
    others_findings: list[BrainRunContextOther] = Field(
        default_factory=list, description="Open findings of other learners about the same subject, as far as this learner "
        "may read what they rest on: name one by `same_as` when a finding is the same problem.")
    predictions_due: list[BrainRunContextPrediction] = Field(
        default_factory=list, description="Predictions of this learner's earlier findings here whose day has come, oldest "
        "first and capped: check each and mark it (`brain_mark_prediction`).")
    budget: BrainRunBudgetLeft
    how: str


class BrainRunRereadIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[int] | None = Field(None, description="Only these of its sources; by default every read none of "
                                      "its outputs cites.")


class BrainRunRereadOut(StrictModel):
    run: int
    unread: int = Field(description="How many of its reads now count as not read: the next run reads them again.")


class BrainRunUnconfirmed(StrictModel):
    reason: str = Field(description="`reading.WAITING` and the rest; empty when it was served before reasons were kept.")
    count: int = Field(description="How many of the run's unconfirmed sessions.")
    text: str = Field(description="The reason in words (`health.WHY`).")


class BrainRunState(StrictModel):
    id: int
    learner: str
    purpose: str
    subject_type: str
    subject: str
    scope: str = Field("", description="The workspace it was started for: it reads that workspace and the ones below.")
    state: str
    created_at: dt.datetime
    finished_at: dt.datetime | None = None
    reads: int = Field(description="Sources it read.")
    sessions: list[BrainRunSession] = Field(description="The ones you read yourself.")
    hidden: int = Field(description="The ones you do not: a count only.")
    unreceived: int = Field(0, description="Sources served whose arrival the run never showed (it never asked past "
                            "their page or quoted them): they do not count as learned and are due again.")
    unconfirmed: list[BrainRunUnconfirmed] = Field(default_factory=list, description="Why those did not arrive.")
    health: str = Field("", description="How the run went at reading: `health.verdict`.")
    problems: list[BrainRunProblem] = Field(default_factory=list, description="What its own turn reported stopped it.")
    context: BrainRunContext | None = Field(None, description="What the run was told when it started, without the ids "
                                            "of the sessions due (their count stays).")
    canopy_version: str = Field("", description="The canopy plugin its turn loaded, which holds the instructions it "
                                "followed. Empty when the machine did not record it.")


class BrainRunPageOut(StrictModel):
    runs: list[BrainRunState]
    next_before: int
    done: bool


class BrainOutputTaskOut(StrictModel):
    task: BrainOutputTask
    output: BrainOutputOut


class BrainTargetIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    learner: str
    workspace: str = Field("", description="This workspace or one below it; empty for the pinned workspace.")
    project: str = Field("", description="A workspace project's handle there, for a project target.")
    cron: str = Field("", description="Its schedule, 5-field cron; empty for daily at 06:00.")
    timezone: str = Field("", description="An IANA time zone; empty for UTC.")
    operator: str = Field("", description="Which of the learner's operators runs it, by slug: one living in that "
                          "workspace or above. Empty: the nearest such operator (named when several are as near).")
    group: str = Field("", description="A learning group's handle there, for a target that reads every project in it.")
    about_agent: str = Field("", description="An agent's slug, of that workspace or below it, for a system learner "
                             "that learns about that one agent (its sessions only).")
    about_person: str = Field("", description="A person's email, for a learner about one person (coaching): its runs "
                              "read only their sessions they agreed to. Yourself, or, for a manager of the workspace, "
                              "a member there who agreed to that kind of learning.")


class BrainTargetOperatorIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    operator: str = Field(min_length=1, description="One of the learner's operators living in the target's workspace "
                          "or above, by slug.")


class LearningOptInIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    classes: list[str] = Field(description="Classes to add: individual, memory, project, system. Only ever adds.")
    people: list[str] = Field(default_factory=list, description="Members' emails, here or in a workspace below.")
    already_agreed: bool = Field(False, description="Also everyone here or below who agreed to any class already.")


class OptInPersonOut(StrictModel):
    email: str
    added: list[str]
    classes: list[str]
    refused: str = ""


class ConsentPersonOut(StrictModel):
    email: str
    name: str
    classes: list[str]
    workspaces: list[str]


class BrainScoreWeek(StrictModel):
    week: dt.date = Field(description="The week's Monday (UTC).")
    open: int = 0
    accepted: int = 0
    fixed: int = Field(0, description="A fix went out: too soon to say the problem stopped, or it came back.")
    done: int = Field(0, description="Fixed, and the problem stopped.")
    dismissed: int = 0


class BrainScoreBand(StrictModel):
    low: float
    high: float
    held: int = Field(0, description="Predictions made at this confidence that came true.")
    missed: int = 0
    pending: int = Field(0, description="Not marked yet.")


class BrainRunHealth(StrictModel):
    run: int
    health: str = Field(description="`ok`, `running`, `failed`, `blind` (served sessions and none arrived), `partial` "
                        "(some did not) or `troubled` (all arrived but it reported a problem): `health.verdict`.")
    served: int = Field(0, description="Sources it was served.")
    unreceived: int = Field(0, description="Served but never shown to arrive: not learned, due again.")
    unconfirmed: list[BrainRunUnconfirmed] = Field(default_factory=list, description="Why those did not arrive.")
    problems: list[BrainRunProblem] = Field(default_factory=list, description="What its own turn reported stopped it.")
    created_at: dt.datetime
    finished_at: dt.datetime | None = None


class BrainTargetScore(StrictModel):
    target: int
    learner: str
    label: str
    workspace: str
    project: str = ""
    weeks: list[BrainScoreWeek] = Field(description="The findings made each week, by where each stands now.")
    open: int = Field(0, description="Made in these weeks and still open.")
    accepted: int = 0
    fixed: int = Field(0, description="A fix went out: too soon to say the problem stopped, or it came back.")
    done: int = Field(0, description="Fixed, and the problem stopped.")
    dismissed: int = 0
    precision: float | None = Field(None, description="The share accepted, fixed or done of those and the dismissed, over these "
                                    "weeks; null while none was decided.")
    by_people: int = Field(0, description="Of those decided, how many a person decided; an agent decided the rest.")
    quiet: str = Field("", description="Why it has never run, in words, for one that is on and has not; else empty.")
    open_now: int = Field(0, description="Open or accepted now and fresh.")
    faded_now: int = Field(0, description="Open or accepted now but faded: no run re-saw it within its type's window.")
    came_back: int = Field(0, description="Made in these weeks as a repeat of a finding already done.")
    bands: list[BrainScoreBand] = Field(default_factory=list, description="How often each band of confidence was right.")
    runs: list[BrainRunHealth] = Field(default_factory=list, description="Its latest runs, newest first: how each went "
                                       "at reading what it was served.")
    health: dict[str, int] = Field(default_factory=dict, description="How many of those runs had each verdict.")


class BrainScorecardOut(StrictModel):
    weeks: list[dt.date] = Field(description="The Mondays the scorecard covers, oldest first.")
    targets: list[BrainTargetScore]


class BrainAutonomyLevel(StrictModel):
    """One step of what learning may fix by itself (`autonomy.Level`)."""

    name: str
    now: bool = Field(description="Whether this is the level today.")
    judged: int = Field(description="How many fixes must have been judged to be here.")
    held: float = Field(description="The least share of them that must have held, allowing for how few there are (the "
                        "lower end of a 95% interval).")
    earned: bool = Field(description="Whether a record earns it. If not, only the workspace's owners choose it.")
    days: int | None = Field(description="Only findings that happened, or were checked, within this many days; null: any "
                             "still fresh.")
    sure: float = Field(description="How sure learning must be today of one seen in two or more sessions, or back after a "
                        "fix.")
    sure_once: float | None = Field(description="How sure it must be of one seen in a single session; null: never those.")


class BrainReviewOut(StrictModel):
    """The findings you should decide this week, ranked, at most `cap` of the `open` ones you may decide."""

    open: int
    cap: int
    findings: list[BrainOutputOut]


class BrainLatelyRun(StrictModel):
    run: int
    learner: str
    scope: str = Field(description="The workspace it was started for.")
    health: str = Field(description="How it went at reading: `health.verdict`.")
    read: int = Field(description="Sessions it read.")
    findings: int
    minutes: int
    minutes_after_reading: int = Field(description="Of those, the ones after its last session was served.")


class BrainLatelyReading(StrictModel):
    runs: int = Field(description="Learning runs that started in the window.")
    running: int
    unwell: int = Field(description="Runs that failed, could not read all they were served, or reported a problem.")
    read: int = Field(description="Sessions read, once for each run that read them.")
    findings: int = Field(description="Outputs those runs raised.")
    minutes: int = Field(description="How long the runs took, added up.")
    minutes_after_reading: int = Field(description="Of those, the ones after each run's last session was served.")
    tokens: int = Field(description="Input and output tokens the machines reported for those runs.")
    runs_without_tokens: int = Field(description="Finished runs no machine reported tokens for: unknown, never zero.")
    slowest: list[BrainLatelyRun]


class BrainLatelyFinding(StrictModel):
    id: int
    title: str
    status: str
    why: str = Field("", description="For a fix that did not hold, what the check saw; for an unfinished one, why it was left.")


class BrainLatelyFixing(StrictModel):
    done: int = Field(description="System findings that became done in the window and still are.")
    done_with_test: int = Field(description="Of those, the ones that name a regression test.")
    done_without_link: int = Field(description="Of those, the ones that name nothing that fixed them.")
    done_raised_since: int = Field(description="Of those, the ones also raised in the window.")
    done_high_stakes: int = Field(description="Of those, the high-stakes ones, which only a person's decision may fix.")
    unfinished: int = Field(description="Taken up in the window and not done.")
    unfinished_named: list[BrainLatelyFinding] = Field(description="The newest of them.")
    reopened: int = Field(description="Fixes from any time that a check in the window found did not hold.")
    reopened_named: list[BrainLatelyFinding] = Field(description="The newest of them.")


class BrainLatelyOut(StrictModel):
    """How learning went over the last hours (`apps/brain/lately.py`)."""

    since: dt.datetime
    hours: int
    reading: BrainLatelyReading
    fixing: BrainLatelyFixing


class BrainFixReason(StrictModel):
    """How many judged fixes held, or did not, for one reason."""

    held: bool
    because: str = Field(description="`brain_mark_prediction`'s reason; `not_said` for a check that gave none; `unchecked`: "
                         "no check says so, the problem was only not seen again, or was seen again or reopened.")
    fixes: int


class BrainAutonomyOut(StrictModel):
    """What learning may fix with nobody asked, and the record that earned it (`apps/brain/autonomy.py`)."""

    judged: int = Field(description="Recent fixes old enough to tell whether the problem stopped.")
    held: int = Field(description="Of those, the ones whose problem has not come back.")
    level: str = Field(description="The level in force: the one chosen, else the one the record earns. Stopped stands "
                       "whatever was chosen.")
    earned: str = Field(description="The level the record earns.")
    chosen: str = Field(description="The level the workspace's owners (or an ancestor's) chose, or empty.")
    chosen_until: dt.datetime | None = Field(description="When that choice ends and the earned level is back.")
    chosen_by: str = Field(description="Who chose it, when they are still here.")
    can_choose: bool = Field(description="Whether you may choose this workspace's level.")
    started_today: int = Field(description="Findings an agent took up since midnight UTC with nobody asking.")
    early_days: int = Field(description="A first look at the newest fixes is taken after this many days. It earns nothing.")
    early_judged: int = Field(description="Recent fixes that have had `early_days` to fail.")
    early_held: int = Field(description="Of those, the ones whose problem has not come back.")
    reasons: list[BrainFixReason] = Field(description="The `judged` fixes by whether they held and what the last check of "
                                          "each said.")
    levels: list[BrainAutonomyLevel] = Field(description="Every level, least first.")
    may_fix: list[BrainOutputOut] = Field(description="The open findings the level offers, best first, at most 200. "
                                          "No number of them a day: all of them are to be worked.")


class BrainPaceIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["", "Careful", "Steady", "Bold", "Maximum"] = Field(
        description="How hard learning works here, least first; empty to go back to the level its fixes earn.")
    days: int = Field(default=7, ge=1, le=31, description="For how many days from now.")


class BrainAuditOut(StrictModel):
    """What a labeller is shown of a randomly drawn finding or session (`apps/brain/audits.py`): never the week, how sure
    the learner was, nor, for a session, what the learner found in it."""

    id: int
    kind: Literal["finding", "session"]
    title: str = Field(description="The finding's title; empty for a session.")
    what_happened: str = Field(default="", description="A finding's account of what went wrong.")
    evidence: list[str] = Field(default_factory=list, description="A finding's quotes.")
    suggested_fix: str = Field(default="", description="What the finding says would fix it.")
    belongs_to: dict = Field(default_factory=dict, description="Where the finding says the fix belongs.")
    session_ids: list[str] = Field(description="The session to judge, or the ones a finding came from, as far as you may "
                                   "read them.")


class BrainAuditsOut(StrictModel):
    pending: list[BrainAuditOut]
    types: list[str] = Field(description="The problem types a session audit may name.")
    causes: list[str] = Field(description="What a real finding's cause may be said to be.")
    places: list[str] = Field(description="What the place a real finding names for the fix may be said to be.")
    fixes: list[str] = Field(description="What a real finding's fix may be said to be.")


class BrainAuditLabelIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["right", "wrong", "unsure", "issues", "none"] = Field(
        description="A finding: is the problem real. A session: did anything go wrong.")
    cause: str = Field(default="", description="A real finding: is the cause it gives right (`causes`).")
    fix: str = Field(default="", description="A real finding: would its fix stop the problem (`fixes`).")
    issues: int = Field(default=0, ge=0, description="A session with issues: how many separate problems.")
    issue_types: list[str] = Field(default_factory=list, description="A session with issues: each kind there was.")
    place: str = Field(default="", description="A real finding: does it name the right place to change (`places`). Left out: not looked at.")
    improvements: int | None = Field(None, ge=0, description="A session: how many clear improvements it showed a need for, "
                                     "though nothing broke. Left out: not looked for.")


class BrainAuditFound(StrictModel):
    id: int
    title: str
    what_happened: str


class BrainAuditLabelOut(StrictModel):
    id: int
    match: bool = Field(description="Whether it is still to be said how many of the problems and improvements you named "
                       "are in `found`.")
    found: list[BrainAuditFound] = Field(description="What the learner had found in the session, when `match`.")


class BrainAuditMatchIn(StrictModel):
    model_config = ConfigDict(extra="forbid")

    caught: int = Field(0, ge=0, description="How many of the problems you named the learner had found too.")
    improvements_caught: int = Field(0, ge=0, description="How many of the improvements you named it had found too.")


class BrainProgressShare(StrictModel):
    count: int
    of: int


class BrainProgressWeek(BrainProgressShare):
    week: dt.date


class BrainProgressPart(StrictModel):
    key: Literal["problems", "read", "place", "caught", "real", "cause", "fix", "held", "imp_caught", "imp_real", "imp_fix",
                 "imp_helped", "runs"]
    about: Literal["problems", "improvements", "all"] = Field(
        description="Whether it is counted over findings of a problem, of an improvement to something that works, or neither.")
    more_is_better: bool
    now: BrainProgressShare
    before: BrainProgressShare
    verdict: Literal["improved", "no_change", "worse", "too_few"]
    earlier: list[BrainProgressWeek] = Field(description="`now` of the rounds before, oldest first.")
    less_often: int = Field(0, description="Of `held`'s fixes now that did not hold, those whose problem happens less than "
                            "before the fix.")


class BrainProgressDriver(StrictModel):
    """The audited sessions of every round that a person typed in, or those no person did."""
    person: bool
    problems: BrainProgressShare = Field(description="The sessions with a problem in them.")
    read: BrainProgressShare = Field(description="The sessions learning had read.")
    caught: BrainProgressShare = Field(description="Of the problems in the sessions it read, those it found.")


class BrainFoundWeek(StrictModel):
    week: dt.date
    raised: int
    taken_up: int = Field(description="Of `raised`, those accepted or done now.")
    declined: int
    waiting: int = Field(description="Of `raised`, those nobody has decided.")


class BrainFound(StrictModel):
    kind: Literal["problems", "improvements", "ideas"]
    weeks: list[BrainFoundWeek] = Field(description="By the week it was raised, oldest first, the last one not over.")


class BrainProgressOut(StrictModel):
    """Is Brain getting better, part by part (`apps/brain/progress.py`)."""

    week: dt.date | None = Field(description="The Monday of the week the latest round of audits asked about.")
    waiting: int = Field(description="Audits drawn and not judged yet.")
    parts: list[BrainProgressPart]
    by_driver: list[BrainProgressDriver] = Field(description="A person's sessions, then those agents ran alone.")
    found: list[BrainFound] = Field(description="What became of what learning raised, by kind, of the outputs you may read.")


# ---- Brain by level (`apps/brain/levels.py`) ------------------------------------------------------------------------

class BrainLevelLearner(StrictModel):
    slug: str
    name: str
    purpose_class: str
    enabled: bool = Field(description="Whether the learner is switched on at all.")
    targets: int = Field(description="Its targets serving this row.")
    operators: list[str] = Field(description="Its operator agents you may see.")
    target_operators: list[str] = Field(description="The agents running this row's targets.")


class BrainLevelCoverage(StrictModel):
    sessions_read: int | None = Field(None, description="Sessions its runs read in the window; null when not learning.")
    people: int | None = Field(None, description="People whose words were in them; null when not learning or fewer "
                               "than `small`.")
    effective_people: float | None = Field(None, description="1 / sum of squared shares: 1 when it learns from one "
                                           "person; null with `people`.")
    consent_class: str = Field(description="The class whose agreement this row counts.")
    consented: int | None = Field(None, description="People here who agreed to that class; null when fewer than "
                                  "`small`.")


class BrainLevelOutput(StrictModel):
    raised: int = Field(description="Outputs raised in the window that you may read.")
    by_kind: dict[str, int] = Field(description="Every live output you may read, by kind.")


class BrainLevelLoop(StrictModel):
    total: int = Field(description="Live outputs you may read.")
    decided: int = Field(description="First decisions in the window.")
    done: int = Field(description="Fixes (done) in the window.")
    open: int = Field(description="Undecided now.")
    open_stale: int = Field(description="Undecided now and raised more than `stale_days` days ago.")
    median_days_to_decide: float | None = None
    median_days_to_fix: float | None = None
    ever_decided: bool = Field(description="Whether anyone ever decided one of them.")


class BrainLevelQuality(StrictModel):
    predictions_checked: int
    predictions_held: int
    audits_labelled: int = Field(description="Randomly drawn findings labelled right or wrong in the window.")
    audit_precision: float | None = Field(None, description="Weighted share labelled right; null until labelled.")


class BrainLevelRow(StrictModel):
    key: str
    label: str
    learning: bool = Field(description="Whether anything is learning for this row.")
    gap: str = Field(description="Why nothing is learning, in words; empty when something is.")
    learners: list[BrainLevelLearner]
    coverage: BrainLevelCoverage | None = None
    output: BrainLevelOutput | None = None
    loop: BrainLevelLoop | None = None
    quality: BrainLevelQuality | None = None
    note: str = ""


class BrainLevel(StrictModel):
    level: Literal["system", "workspace", "project", "agent", "app", "person", "team"]
    title: str
    question: str
    learning: bool = Field(description="Whether any row of this level is learning.")
    rows: list[BrainLevelRow]


class BrainLevelsOut(StrictModel):
    """How Brain is doing at each level, for the pinned workspace and the ones below it you manage."""

    workspace: str
    workspaces: list[str] = Field(description="The workspaces counted.")
    days: int = Field(description="The window, in days.")
    since: dt.datetime
    small: int = Field(description="A count of people below this is null.")
    stale_days: int
    levels: list[BrainLevel]


class KnowledgeEntityOut(StrictModel):
    id: int
    type: str
    key: str
    namespace: str
    name: str = Field(description="As this reader is shown it: a derived thing by its output's title, a project you "
                                  "cannot read as such, a person as you or by name")


class KnowledgeEvidenceOut(StrictModel):
    kind: Literal["output", "project", "workspace", "hcp_entry"]
    ref: str


class KnowledgeFactOut(StrictModel):
    id: int
    workspace: str
    namespace: str
    subject: int
    predicate: str
    object: int | None = None
    value: dict = Field(default_factory=dict)
    confidence: float | None = None
    verification: str
    valid_from: dt.datetime
    valid_to: dt.datetime | None = None
    recorded_at: dt.datetime
    superseded_at: dt.datetime | None = None
    evidence: list[KnowledgeEvidenceOut]
    basis: Literal["declared", "inferred", "attested"] = Field(
        default="inferred", description="How it was made, in HCP's words: declared by its subject, inferred by a "
                                        "model, attested by a record or someone other than its subject")
    cite: str = Field(default="", description="How an answer names this fact (`fact:<id>`), so a reader can check it")


class KnowledgeAboutOut(StrictModel):
    entity: KnowledgeEntityOut
    entities: list[KnowledgeEntityOut]
    facts: list[KnowledgeFactOut]
    as_of: dt.datetime | None = None
    known_at: dt.datetime | None = None
    notes: list[str] = Field(default_factory=list)


class KnowledgeSearchOut(StrictModel):
    entities: list[KnowledgeEntityOut]


class KnowledgeCountsOut(StrictModel):
    facts: int
    by_predicate: dict[str, int]
    by_subject_type: dict[str, int]
    by_basis: dict[str, int] = Field(default_factory=dict)
    by_verification: dict[str, int] = Field(default_factory=dict)
    by_origin: dict[str, int] = Field(default_factory=dict)


class KnowledgeHealthOut(StrictModel):
    facts: int = Field(description="Current facts you may see here and below")
    unverified_share: float | None = Field(description="Of them, the share neither a person nor a blind audit has "
                                                       "confirmed or refuted")
    by_basis: dict[str, int]
    by_verification: dict[str, int]
    by_origin: dict[str, int] = Field(description="By where they come from: output, project, hcp, learned")
    learner_stated: int = Field(description="Findings whose learner stated what they touch (`body.facts`); checked "
                                            "by the finding's own blind audit")
    proposals_open: dict[str, int] = Field(description="Open consolidation proposals you may see, by kind")
    proposals_decided: dict[str, int] = Field(description="Decided ones you may see, by state")


class KnowledgeProposalOut(StrictModel):
    id: int
    kind: Literal["merge", "contradiction"]
    workspace: str
    subject: KnowledgeEntityOut
    other: KnowledgeEntityOut | None = None
    reason: dict
    state: str
    created_at: dt.datetime
    decided_at: dt.datetime | None = None


class KnowledgeProposalsOut(StrictModel):
    proposals: list[KnowledgeProposalOut]


class KnowledgeDecideIn(StrictModel):
    decision: Literal["accept", "reject"] = Field(
        description="merge: accept folds the newer finding into the older (as `merge_outputs`). contradiction: "
                    "accept agrees the fix or lesson did not hold and sets the fixed finding back to accepted; "
                    "reject keeps it done. Either way it is never proposed again.")


class KnowledgeLearnedIn(StrictModel):
    output: int = Field(description="The Brain output (finding, practice, pattern or risk) your agent took up")
    taken: bool = Field(default=True, description="false takes it back")


class KnowledgeLearnedOut(StrictModel):
    agent: str
    output: int
    taken: bool
    changed: bool
