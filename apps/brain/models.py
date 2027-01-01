"""The brain's own tables: what may be learned from (`BrainSource`), who is in it
(`SourceParticipant`), who agreed to what (`LearningConsent`, `SourceExclusion`) and what
learns (`BrainCapability`). `docs/architecture/brain.md` says how they connect; the one
question they answer together is `eligibility.eligible`.

Nothing here holds words. A source POINTS at a session; the session's own rows hold what
was said, and every rule about them (sensitive, a contact's, deleted by its person) is read
live from the session, never copied here."""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone

#: What a person can agree canopy learns from their sessions for. The class names are
#: the contract: a capability declares one, a consent lists some.
INDIVIDUAL, MEMORY, PROJECT, SYSTEM = "individual", "memory", "project", "system"
#: `aggregate`: a person's sessions only ever count toward patterns seen across many people (`apps/brain/aggregate.py`),
#: never quoted, never cited, never shown as theirs. Agreeing to `system` (which may quote) agrees to this too.
AGGREGATE = "aggregate"
#: The class of a learner that asks other learners' questions (`modes`) and holds nothing itself. Not one of `CLASSES`:
#: nobody agrees to it, so nothing is read or kept under it, only under the class of the learner whose question it is.
GENERAL = "general"
CLASSES = (INDIVIDUAL, MEMORY, PROJECT, SYSTEM, AGGREGATE)
#: A class a consent grants without naming it, because a class it does name allows strictly more.
IMPLIED_BY = {AGGREGATE: (SYSTEM,)}
#: Where a brain run's conversation records its run (`canopy_sessions.models.BRAIN_RUN_METADATA_KEY`).
BRAIN_RUN_KEY = "brain_run"
#: Classes that learn about ONE PERSON from their own words (only that person's consent
#: counts) versus the ones that learn about a project or canopy from everyone's (every
#: human participant must agree).
ABOUT_A_PERSON = frozenset({INDIVIDUAL, MEMORY})
SHARED = frozenset({PROJECT, SYSTEM, AGGREGATE})
#: Classes that learn about canopy itself, run and decided by the admins of the workspace they read.
CANOPY_WIDE = frozenset({SYSTEM, AGGREGATE})


def agrees(classes, cls: str) -> bool:
    """Does a consent naming `classes` allow `cls`: named, or implied by one it names (`IMPLIED_BY`)."""
    named = set(classes or ())
    return cls in named or any(c in named for c in IMPLIED_BY.get(cls, ()))

#: What a run, a target or an output is about.
SUBJECT_TYPES = ("person", "project", "group", "agent", "system")


def person_id(subject_type: str, subject: str) -> int | None:
    """The user id a (`subject_type`, `subject`) pair is about, or None: not about a person, or not a user id."""
    return int(subject) if subject_type == "person" and (subject or "").isdecimal() else None


def project_id(subject_type: str, subject: str) -> int | None:
    """The `AgentProject` pk a (`subject_type`, `subject`) pair is about, or None."""
    return int(subject) if subject_type == "project" and (subject or "").isdecimal() else None


def agent_id(subject_type: str, subject: str) -> int | None:
    """The `Agent` pk a (`subject_type`, `subject`) pair is about, or None: a system learner aimed at one agent."""
    return int(subject) if subject_type == "agent" and (subject or "").isdecimal() else None


def group_id(subject_type: str, subject: str) -> int | None:
    """The `LearningGroup` pk a (`subject_type`, `subject`) pair is about, or None."""
    return int(subject) if subject_type == "group" and (subject or "").isdecimal() else None


class BrainSource(models.Model):
    """One thing canopy could learn from. A session today; later a meeting, a mail thread,
    a channel ingest, a document (`kind`). Holds no content."""

    SESSION = "session"
    KIND_CHOICES = [(SESSION, "Session")]
    OPEN, WITHDRAWN = "open", "withdrawn"
    STATE_CHOICES = [(OPEN, "Open"), (WITHDRAWN, "Withdrawn")]
    #: Why a source is shut to every use. Read LIVE from the session by `eligibility`;
    #: this column is what a screen shows and what the last refresh saw.
    SEALED_SENSITIVE, SEALED_CONTACT, SEALED_DELETED = "sensitive", "contact", "words_deleted"
    #: A learning run's own conversation (`BRAIN_RUN_KEY`): what it says is other people's sessions retold.
    SEALED_BRAIN_RUN = "brain_run"

    kind = models.CharField(max_length=24, choices=KIND_CHOICES, default=SESSION)
    #: The source's id within its kind (a session's uuid). The key; `session` is the
    #: typed pointer for the one kind that exists.
    ref = models.CharField(max_length=64)
    session = models.ForeignKey("canopy_sessions.Session", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="brain_sources")
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    state = models.CharField(max_length=12, choices=STATE_CHOICES, default=OPEN)
    sealed_reason = models.CharField(max_length=16, blank=True, default="")
    #: Its session worked on something of ANOTHER organisation, so no learning of this one reads it (`elsewhere.py`).
    elsewhere = models.BooleanField(default=False, db_default=False)
    #: When the associator should look at this source next (`associate.run_due`, the one column it asks, indexed
    #: over open sources): when it is made, then by an activity fold, so a burst of folds is one look; null once
    #: looked at.
    associate_due_at = models.DateTimeField(null=True, blank=True, default=timezone.now)
    #: When it was last looked at; null means never.
    associated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "ref"], name="brain_source_one_per_ref")]
        indexes = [models.Index(fields=["associate_due_at"], condition=models.Q(state="open"),
                                name="brain_source_due")]


class SourceParticipant(models.Model):
    """A person whose words are in a source, filled only from what canopy already knows
    (`participants.py`). Agents are never participants. A CONTACT is, and makes the source
    ineligible for every shared use."""

    CREATOR, PARTICIPANT, BOX_OWNER = "creator", "participant", "box_owner"
    HOW_CHOICES = [(CREATOR, "Started it"), (PARTICIPANT, "In it"), (BOX_OWNER, "Owns the box it ran on")]

    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="participants")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                             related_name="+")
    contact = models.ForeignKey("contacts.Contact", null=True, blank=True, on_delete=models.CASCADE,
                                related_name="+")
    how = models.CharField(max_length=12, choices=HOW_CHOICES, default=PARTICIPANT)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(user__isnull=False, contact__isnull=True)
                           | models.Q(user__isnull=True, contact__isnull=False)),
                name="brain_participant_user_xor_contact"),
            models.UniqueConstraint(fields=["source", "user"], condition=models.Q(user__isnull=False),
                                    name="brain_participant_one_user"),
            models.UniqueConstraint(fields=["source", "contact"], condition=models.Q(contact__isnull=False),
                                    name="brain_participant_one_contact"),
        ]


class LearningConsent(models.Model):
    """A person's agreement to canopy learning, by purpose class. One live row per person.

    The person, as themselves, makes or changes it (`consent.py`, `api.py`); a workspace's manager
    may only ADD classes for its members (`consent.admin_opt_in`), never take one away. `CoachingOptIn` is carried over as the
    `individual` class and still written beside this row until its readers move."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="learning_consents")
    #: Subset of `CLASSES`.
    classes = models.JSONField(default=list)
    #: Workspace slugs the consent covers; empty means every workspace the person is in.
    workspaces = models.JSONField(default=list, blank=True)
    #: With `workspaces` set: whether a workspace the person was not in at the last edit
    #: (not in `known_workspaces`) is covered too.
    include_new = models.BooleanField(default=True)
    #: The person's workspaces when `workspaces` was last set; what makes one "new".
    known_workspaces = models.JSONField(default=list, blank=True)
    #: Deny-only rules, each `{"capability"?, "purpose"?, "class"?, "workspace"?}`; a rule
    #: denies a use when every key it names matches (`eligibility.rule_denies`).
    standing_rules = models.JSONField(default=list, blank=True)
    #: Words a capability must be shown with every read of the person's sessions.
    directives = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["user"], condition=models.Q(revoked_at__isnull=True),
                                               name="learning_consent_one_live")]


class SourceExclusion(models.Model):
    """One person taking one source out of learning. Its own row, so removing it later
    restores nothing the cascade already withdrew (`cascade.py`)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="exclusions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "source"], name="brain_exclusion_one")]


class BrainCapability(models.Model):
    """Something that learns: registered by a canopy admin (`registry.py`), in one purpose
    class, declaring the purposes it reads for. A capability may only NARROW its class's
    audience, never widen it."""

    slug = models.SlugField(max_length=64, unique=True)
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    purpose_class = models.CharField(max_length=12)
    #: What the capability learns ABOUT: `person` or `project`; fixed by the class.
    subject_type = models.CharField(max_length=12, default="person")
    purposes = models.JSONField(default=list, blank=True)
    source_kinds = models.JSONField(default=list, blank=True)
    output_kinds = models.JSONField(default=list, blank=True)
    #: Who sees its outputs; derived from the class, may only narrow it.
    audience = models.JSONField(default=list, blank=True)
    #: The agents that may operate it: run its targets and fix what it found. Each operates only where it lives and
    #: below (`registry.placed`), so one learner has operators in several organisations and none reads another's.
    #: Which one runs a target is that target's own (its schedule's agent, `BrainTarget.operator`).
    operators = models.ManyToManyField("agents.Agent", blank=True, related_name="+")
    #: What a run of it starts with: one plugin command, `/<plugin>:<skill> [args]`, run by an operator.
    entry = models.CharField(max_length=300, blank=True, default="")
    #: The canopy admin who registered it: whom its runs answer to (`runs.start`).
    registered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="+")
    enabled = models.BooleanField(default=False)
    #: How much of a session its runs read: a view of the core read (`transcript_read.VIEWS`), the whole
    #: session (`full`) unless narrowed. May only narrow (`registry.update`), and each change is an event.
    scope = models.CharField(max_length=16, default="full", db_default="full")
    created_at = models.DateTimeField(auto_now_add=True)


class ProjectSignature(models.Model):
    """What a project looks like in a session's recorded activity: the parameters `associate.evaluate`
    tests. Seeded from the sessions certainly on the project (`associate.seed_signature`), then only
    ever added to. Metadata about code and tool names, never words."""

    project = models.OneToOneField("agents.AgentProject", on_delete=models.CASCADE, related_name="brain_signature")
    repo = models.CharField(max_length=100, blank=True, default="")
    remote = models.CharField(max_length=200, blank=True, default="")
    #: Repo-relative directories (`connect_labs/supply_chain`), matched on whole path segments.
    paths = models.JSONField(default=list, blank=True)
    exclude_paths = models.JSONField(default=list, blank=True)
    #: Matched against a tool's name after `mcp__<server>__` (`supply_chain_`).
    mcp_prefixes = models.JSONField(default=list, blank=True)
    #: fnmatch patterns over a session's branches: a WEAK signal.
    branch_patterns = models.JSONField(default=list, blank=True)
    #: Lower-case words in a session's title, branches and working folders: a WEAK signal.
    name_terms = models.JSONField(default=list, blank=True)
    #: The project's own PRs, `{"<owner/name>#<number>": {"cross_cutting": false}}`. A cross-cutting one is weak.
    prs = models.JSONField(default=dict, blank=True)
    mcp_min = models.PositiveSmallIntegerField(default=3)
    seeded_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class SourceLink(models.Model):
    """A source's tie to a subject. Metadata only: a link confers no read by itself, and only a `core`
    link ever opens the project read leg (`readers.py`). One row per (source, subject); the strongest layer
    wins (`associate.RANK`), and a person's own rejection sticks."""

    PERSON, PROJECT_SUBJECT = "person", "project"
    DISPATCHED, SIGNALS, JUDGED, DECLARED = "dispatched", "signals", "judged", "declared"
    HOW_CHOICES = [(DISPATCHED, "Dispatched from a task"), (SIGNALS, "Signals in its activity"),
                   (JUDGED, "A model's call"), (DECLARED, "Declared")]
    CORE, ADJACENT, CANDIDATE, REJECTED = "core", "adjacent", "candidate", "rejected"
    TIER_CHOICES = [(CORE, "Core"), (ADJACENT, "Adjacent"), (CANDIDATE, "Candidate"), (REJECTED, "Rejected")]

    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="links")
    subject_type = models.CharField(max_length=16, default=PROJECT_SUBJECT)
    #: The subject's id as text (an `AgentProject` pk for a project), so later subject types fit.
    subject = models.CharField(max_length=64)
    how = models.CharField(max_length=12, choices=HOW_CHOICES)
    tier = models.CharField(max_length=12, choices=TIER_CHOICES)
    confidence = models.FloatField(null=True, blank=True)
    #: Short reasons ("owns 1 project PR(s)", "task 41"): ids and counts, never a quote.
    evidence = models.JSONField(default=list, blank=True)
    #: The model that judged it, for `how == judged`.
    model = models.CharField(max_length=64, blank=True, default="")
    by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                           related_name="+")
    by_agent = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    #: Everyone else who rejected it (user ids), besides `by`: each person's rejection sticks until THEY take it back,
    #: so when `by` does, the next of these holds it (`associate.undeclare`).
    rejected_by = models.JSONField(default=list, blank=True, db_default=[])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "subject_type", "subject"],
                                               name="brain_link_one_per_subject")]
        indexes = [models.Index(fields=["subject_type", "subject", "tier"], name="brain_link_by_subject")]


class ReportingLine(models.Model):
    """`manager` is `person`'s manager in `workspace`, set by a workspace owner (`reporting.py`). The
    one thing it opens is a manager reading their reports' `individual` OUTPUTS (never a transcript):
    canopy had no manager relationship before this. Ending one sets `ended_at`; every change is an
    event."""

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    manager = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    set_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["workspace", "person"], condition=models.Q(ended_at__isnull=True),
                                    name="brain_one_live_manager"),
            models.CheckConstraint(condition=~models.Q(person=models.F("manager")), name="brain_not_own_manager"),
        ]


class BrainOutput(models.Model):
    """What a learning feature produced, through `brain_emit`: about one subject, for its audience. The
    `body` is the output's own words; `OutputLineage` says which sources it came from, so a removal can
    reach it."""

    ACTIVE, WITHDRAWN, STALE = "active", "withdrawn", "stale"
    STATE_CHOICES = [(ACTIVE, "Active"), (WITHDRAWN, "Withdrawn"), (STALE, "A source was removed")]

    capability = models.ForeignKey(BrainCapability, on_delete=models.PROTECT, related_name="outputs")
    kind = models.CharField(max_length=40)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    #: Who or what it is about: `person` (a user id), `project` (an `AgentProject` pk) or `group` (a `LearningGroup` pk).
    subject_type = models.CharField(max_length=16)
    subject = models.CharField(max_length=64)
    title = models.CharField(max_length=300, blank=True, default="")
    body = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=12, choices=STATE_CHOICES, default=ACTIVE)
    turn_id = models.CharField(max_length=40, blank=True, default="")
    #: The run that emitted it, and a hash of what it said and cited, so emitting twice is one output.
    run = models.ForeignKey("brain.BrainRun", null=True, blank=True, on_delete=models.SET_NULL, related_name="outputs")
    fingerprint = models.CharField(max_length=64, blank=True, default="")
    #: Where it stands with the people who act on it (`findings.STATUSES`), apart from `state`, which is the cascade's.
    #: Set by a person who may act on it (`findings.may_set`); a repeat folds into an open or accepted one.
    status = models.CharField(max_length=12, default="open", db_default="open")
    status_at = models.DateTimeField(null=True, blank=True)
    #: Why, in the words of whoever set it (`findings.set_status`): shown on it, and told to its learner's next runs.
    status_why = models.CharField(max_length=2000, blank=True, default="", db_default="")
    status_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")
    #: When somebody last looked at it and said where it stands or said it again: what `recheck` counts from.
    checked_at = models.DateTimeField(null=True, blank=True)
    #: When a person last set its status, or said again the one it has, themselves: a check never goes against that.
    person_said_at = models.DateTimeField(null=True, blank=True)
    #: What makes two outputs the same thing, as the run that emitted it names it (a short slug); "" never folds.
    key = models.CharField(max_length=200, blank=True, default="", db_default="")
    #: How many emits folded into it (the first counts), and when the last one did.
    seen = models.PositiveIntegerField(default=1, db_default=1)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    #: The output this one was merged into as the same problem (`findings.merge`, status `duplicate`): a repeat of its
    #: key folds there.
    merged_into = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="merged")
    #: On a duplicate, what the merge moved into the other one, so it can be undone (`findings.split`): ids, hashes and
    #: the other one's notes of sessions out of its count, never a quote. {} otherwise, and on one merged before this was kept.
    merge_took = models.JSONField(default=dict, blank=True, db_default={})
    #: The `done` finding of the same kind and key this one is a repeat of (`findings.came_back_of`): it came back after
    #: it was acted on, which is how a learner's fixes are measured.
    recurs_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="recurrences")
    #: When each emit saw it (`findings.SIGHTINGS_KEPT` newest, ISO times with the run): its sightings over time.
    sightings = models.JSONField(default=list, blank=True, db_default=[])
    #: How sure its learner is, what is at stake, the next step and a prediction to check (`judgment`); {} on an output
    #: that is not a finding.
    judgment = models.JSONField(default=dict, blank=True, db_default={})
    #: What the shadow auto-decider would decide for it while open (`autodecide`): {would, rule, at}, or {}. It changes
    #: nothing; a person's later decision is compared with it, which is how the auto-decider earns the right to act.
    shadow = models.JSONField(default=dict, blank=True, db_default={})
    #: What fixed it (`evidence`): [{kind, url}], a pull request, commit, task or other link, given when it is marked
    #: done (an agent must give one) or added after. [] when nobody said.
    fix_refs = models.JSONField(default=list, blank=True, db_default=[])
    #: How that stops the problem and what was tried to show it (`proof`): {how, checked}. {} when a person marked it done
    #: and said neither.
    fix_proof = models.JSONField(default=dict, blank=True, db_default={})
    #: The one thing that has to change to fix it, `type:key` as the graph names it (`places`): whoever looks after that
    #: has it on their list. "" when its own subject fixes it, or nobody knows.
    fix_in = models.CharField(max_length=300, blank=True, default="", db_default="", db_index=True)
    #: Who set or cleared `fix_in`; null while only runs have. A run never changes what one of them said.
    fix_in_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name="+")
    #: The task of its project it became (`to_task.file`, the only writer).
    task = models.ForeignKey("agents.AgentTask", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def subject_user_id(self) -> int | None:
        """The person it is about (a user id), or None (`person_id`)."""
        return person_id(self.subject_type, self.subject)

    @property
    def subject_project_id(self) -> int | None:
        """The project it is about (an `AgentProject` pk), or None (`project_id`)."""
        return project_id(self.subject_type, self.subject)

    @property
    def subject_group_id(self) -> int | None:
        """The learning group it is about (a `LearningGroup` pk), or None (`group_id`)."""
        return group_id(self.subject_type, self.subject)

    @property
    def subject_agent_id(self) -> int | None:
        """The agent it is about (an `Agent` pk), or None (`agent_id`)."""
        return agent_id(self.subject_type, self.subject)

    class Meta:
        indexes = [models.Index(fields=["subject_type", "subject", "state"], name="brain_output_by_subject"),
                   models.Index(fields=["capability", "workspace", "key"], name="brain_output_by_key")]
        constraints = [models.UniqueConstraint(fields=["run", "fingerprint"], condition=~models.Q(fingerprint=""),
                                               name="brain_output_once_per_run")]


class OutputOpened(models.Model):
    """A person opened an output on a page (`opened.record`, the only writer): one row for each person, never an agent."""

    output = models.ForeignKey(BrainOutput, on_delete=models.CASCADE, related_name="opened")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    last_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["output", "user"], name="brain_output_opened_once_each")]


class OutputLineage(models.Model):
    """One output's one source: written by `brain_emit` from the turn's ACTUAL reads, so the cascade
    knows what to withdraw. `output_kind` names the store (`brain.output` now; an existing store later
    carries its own kind). `participant_scope` is the people whose words were in the source at the time:
    the consents the output carries.

    An output carries a row for EVERY source its run had read when it was written, not only those it cites: what a
    run read is all in its context, so a removal of any of them reaches the output (as it reaches the run's artifacts
    and conversation). `cited` marks the ones it names as its evidence, which are what a screen shows."""

    output_kind = models.CharField(max_length=40, default="brain.output")
    output_id = models.CharField(max_length=64)
    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="lineage")
    participant_scope = models.JSONField(default=list, blank=True)
    cited = models.BooleanField(default=True, db_default=True)
    #: The OTHER learners whose reads of this source fed the output, `[slug, purpose]` each (`alike`): a person who stops
    #: one of them reading their sessions reaches the output as one who stops its own learner does (`cascade`).
    learners = models.JSONField(default=list, blank=True, db_default=[])
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["output_kind", "output_id", "source"],
                                               name="brain_lineage_one")]
        indexes = [models.Index(fields=["output_kind", "output_id"], name="brain_lineage_by_output")]


class LookAlike(models.Model):
    """Two open findings of different learners that look like one problem (`alike.look`) and could not be merged by
    themselves, offered to the people who read both. Ids and a score, never a word. `apart_at` is when one of them said
    they are different: it stays, so the pair is neither merged nor offered again."""

    older = models.ForeignKey(BrainOutput, on_delete=models.CASCADE, related_name="+")
    newer = models.ForeignKey(BrainOutput, on_delete=models.CASCADE, related_name="+")
    score = models.FloatField()
    apart_at = models.DateTimeField(null=True, blank=True)
    apart_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["older", "newer"], name="brain_look_alike_one")]


class BrainRun(models.Model):
    """One run of a learning feature: a conversation of its operator agent, whose turn is an ordinary full-profile
    turn of that agent set up by the learning system (`context`), reading the sessions due only through `brain_read`
    and recording what it makes against them (`lineage`). The server makes it (`runs.start`); nothing a turn says
    makes one."""

    OPEN, DONE, FAILED = "open", "done", "failed"
    STATE_CHOICES = [(OPEN, "Open"), (DONE, "Done"), (FAILED, "Failed")]

    capability = models.ForeignKey(BrainCapability, on_delete=models.PROTECT, related_name="runs")
    #: What it is about: `person` (a user id), `project` (a project pk), `group` (a learning group pk) or `system`
    #: (its `scope`).
    subject_type = models.CharField(max_length=16)
    subject = models.CharField(max_length=64, blank=True, default="")
    #: The one purpose this run reads for (one of its feature's declared purposes).
    purpose = models.CharField(max_length=40)
    #: The workspace the run was started for (a slug; "" for none): it reads only eligible sources of that workspace
    #: and the ones below it (`reading.candidates`), and what it emits is that workspace's (`emit`), seen by its
    #: owners and its ancestors' (`outputs.visible_to`). A `system` run's subject is this slug too, so one run is
    #: open per feature and workspace (`brain_one_open_run`).
    scope = models.CharField(max_length=64, blank=True, default="", db_default="")
    #: Unused: what a run reads is bounded by its target's window of recent activity (`reading.window_start`), never by
    #: a source id. Kept only because migrations are additive.
    floor = models.BigIntegerField(default=0)
    #: Its conversation (`canopy_sessions.Session`, `metadata.brain_run`).
    session = models.ForeignKey("canopy_sessions.Session", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="+")
    state = models.CharField(max_length=8, choices=STATE_CHOICES, default=OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    #: The target it ran for (`BrainTarget`), when one started it: its schedule's fire or its Run now.
    target = models.ForeignKey("BrainTarget", null=True, blank=True, on_delete=models.SET_NULL, related_name="runs")
    #: The schedule slot it answers (null for a Run now): one run per target and slot, however many firers report it.
    slot = models.DateTimeField(null=True, blank=True)
    #: The context document the run was started with (`context.document`, typed by `schemas.BrainRunContext`, with
    #: its `version`): what its turn was told, kept as it was told. Ids and names, never a word of a session.
    context = models.JSONField(default=dict, blank=True, db_default={})
    #: What stopped it, as its own turn reported it (`health.report`, `brain_report`): a list of `{kind, detail,
    #: sources, at}`, the detail scrubbed and about the run, never a session's words. A run cannot emit a finding about
    #: its own reading (a finding quotes a session it read), so this is where that goes.
    problems = models.JSONField(default=list, blank=True, db_default=[])
    #: For a run that asks several learners' questions (`modes`, `lanes`): which, each `{learner, purpose, subject_type,
    #: subject, scope}`, fixed as it starts. Empty for a run that asks its own learner's.
    lanes = models.JSONField(default=list, blank=True, db_default=[])

    @property
    def subject_user_id(self) -> int | None:
        """The person it is about (a user id), or None (`person_id`)."""
        return person_id(self.subject_type, self.subject)

    @property
    def subject_group_id(self) -> int | None:
        """The learning group it is about (a `LearningGroup` pk), or None (`group_id`)."""
        return group_id(self.subject_type, self.subject)

    @property
    def subject_agent_id(self) -> int | None:
        """The agent it is about (an `Agent` pk), or None (`agent_id`)."""
        return agent_id(self.subject_type, self.subject)

    class Meta:
        #: One open run per feature and subject: two workers starting the same run race on this, not on a read.
        constraints = [models.UniqueConstraint(fields=["capability", "subject_type", "subject"],
                                               condition=models.Q(state="open"), name="brain_one_open_run"),
                       models.UniqueConstraint(fields=["target", "slot"], condition=models.Q(slot__isnull=False),
                                               name="brain_one_run_per_slot")]
        #: What a feature already learned about a subject (`reading.learned`), and a target's day (`budget`).
        indexes = [models.Index(fields=["capability", "subject_type", "subject", "state"], name="brain_run_by_subject"),
                   models.Index(fields=["target", "created_at"], name="brain_run_by_target_day")]


class LearningGroup(models.Model):
    """Several things in canopy learned from together, and nothing more (`groups.py`): a name, what to look for across
    them, and its members. It has no board, people, lead or files; each project in it keeps its own learning."""

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    #: How callers name it, unique in its workspace.
    handle = models.CharField(max_length=60)
    name = models.CharField(max_length=200)
    #: What to look for across its members, in its people's words: its runs are told it.
    about = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["workspace", "handle"], name="brain_group_handle")]


class LearningGroupMember(models.Model):
    """One thing in a learning group: a project. A row is never deleted while its group is there, because who reads what
    the group found is whoever reads everything it ever held (`groups.readable`): one taken out is stamped `left_at`, and
    one whose project is gone (null) is read by nobody."""

    group = models.ForeignKey(LearningGroup, on_delete=models.CASCADE, related_name="members")
    project = models.ForeignKey("agents.AgentProject", null=True, on_delete=models.SET_NULL,
                                related_name="learning_groups")
    added_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    added_at = models.DateTimeField(auto_now_add=True)
    left_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["group", "project"], name="brain_group_member_once")]


class BrainTarget(models.Model):
    """Where a learner runs: a workspace (its subtree), a workspace project (the sessions `core`-tied to it), a learning
    group (the sessions `core`-tied to any of its projects), one person (a per-person learner: their own sessions) or
    one agent (a system learner: that agent's sessions). A learner
    with no target never runs. Each target has its own runs, what they read (`reading.learned`) and findings, and is
    started by its own `schedule`: a normal canopy schedule on the learner's operator agent (`harness.AgentSchedule`),
    whose fire starts a brain run instead of a plain turn (`targets.announce`, registered in `harness.schedule_hooks`).
    Deleting the schedule deletes the target. Added and removed on the target workspace's brain page by its owners and
    admins (or an ancestor's), `targets.add` / `targets.remove`."""

    capability = models.ForeignKey(BrainCapability, on_delete=models.CASCADE, related_name="targets")
    #: The workspace it covers (with its subtree); for a project's or a group's target, that one's own workspace.
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    #: A workspace project; null for a workspace or group target.
    project = models.ForeignKey("agents.AgentProject", null=True, blank=True, on_delete=models.CASCADE,
                                related_name="+")
    #: A learning group; null for a workspace or project target.
    group = models.ForeignKey(LearningGroup, null=True, blank=True, on_delete=models.CASCADE, related_name="targets")
    #: The one person a per-person learner (coaching) learns about: its runs read only their sessions that they agreed
    #: to, and what it writes is theirs (`ABOUT_A_PERSON`). Only that person aims one at themselves.
    person = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                               related_name="+")
    #: One agent a system learner learns about: its runs read only that agent's sessions in the workspace's subtree,
    #: and its findings are about that agent (`body.fix_belongs.agent`).
    agent = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    #: Its schedule, on the agent that operates this target: one of its learner's operators, placed here or above.
    schedule = models.OneToOneField("harness.AgentSchedule", on_delete=models.CASCADE, related_name="brain_target")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    #: The person who answers for it: whoever aimed it, or the person an agent did it for (`actor.Actor.person`). A
    #: workspace's own list is opened only by what both may do (`lanes.may_file`). Null on one aimed before this was kept.
    created_for = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    #: Its budget (`budget.py`): sessions a run reads and outputs it writes; runs, outputs and tokens per UTC day.
    #: A run stops cleanly at a cap: `brain_read` serves nothing more, `brain_emit` refuses, a fire starts nothing.
    max_sources_per_run = models.PositiveIntegerField(default=50, db_default=50)
    max_outputs_per_run = models.PositiveIntegerField(default=20, db_default=20)
    max_runs_per_day = models.PositiveIntegerField(default=4, db_default=4)
    max_outputs_per_day = models.PositiveIntegerField(default=50, db_default=50)
    #: Null: no token cap. Checked before a run starts, from what the boxes reported (`events.SessionUsage`).
    max_tokens_per_day = models.PositiveBigIntegerField(null=True, blank=True)
    #: How far back its runs read: only sessions active in the last this many days (`budget.lookback_days`; null: the
    #: kind's default). And how long an open finding nobody re-sees stays fresh (`budget.fade_days`; null: the default).
    lookback_days = models.PositiveIntegerField(null=True, blank=True)
    fade_days = models.PositiveIntegerField(null=True, blank=True)
    #: The fade window by a finding's type (`budget.fade_days_for`): {type: days}, over `budget.FADE_BY_TYPE`.
    fade_days_by_type = models.JSONField(default=dict, blank=True, db_default={})
    #: How long a dismissed finding's repeats fold into it and stay dismissed (`budget.dismiss_cooldown_days`; null:
    #: the default).
    dismiss_cooldown_days = models.PositiveIntegerField(null=True, blank=True)

    @property
    def operator(self):
        """The agent that operates this target: its schedule's agent."""
        return self.schedule.agent

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["capability", "workspace"],
                                    condition=models.Q(project__isnull=True, group__isnull=True, person__isnull=True,
                                                       agent__isnull=True),
                                    name="brain_one_workspace_target"),
            models.UniqueConstraint(fields=["capability", "person"], condition=models.Q(person__isnull=False),
                                    name="brain_one_person_target"),
            models.UniqueConstraint(fields=["capability", "agent"], condition=models.Q(agent__isnull=False),
                                    name="brain_one_agent_target"),
            models.UniqueConstraint(fields=["capability", "project"], condition=models.Q(project__isnull=False),
                                    name="brain_one_project_target"),
            models.UniqueConstraint(fields=["capability", "group"], condition=models.Q(group__isnull=False),
                                    name="brain_one_group_target"),
            models.CheckConstraint(condition=models.Q(project__isnull=True) | models.Q(group__isnull=True),
                                   name="brain_target_is_one_thing"),
            models.CheckConstraint(condition=(models.Q(person__isnull=True) | models.Q(project__isnull=True,
                                                                                   group__isnull=True,
                                                                                   agent__isnull=True))
                                   & (models.Q(agent__isnull=True) | models.Q(project__isnull=True,
                                                                             group__isnull=True)),
                                   name="brain_target_names_one_subject"),
        ]


class BrainRunRead(models.Model):
    """A source a run actually read: what `brain_emit` checks every cited source against, and the
    lineage an output is written from."""

    run = models.ForeignKey(BrainRun, on_delete=models.CASCADE, related_name="reads")
    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="+")
    read_at = models.DateTimeField(auto_now_add=True)
    #: How far into the session it read: the last row (`Message.turn_index`) served. A session that grew well past it
    #: since a clean read is due again, from here (`reading.REREAD_ROWS`). Null: unknown (read before it was kept).
    through = models.IntegerField(null=True, blank=True)
    #: The triage verdict it was served under (`triage`): its score and one-line reason. Null: read before triage.
    triage_score = models.IntegerField(null=True, blank=True)
    triage_reason = models.CharField(max_length=200, blank=True, default="")
    #: Whether the run showed it got what it was served (`reading.acknowledge`): a later `brain_read` passing back the
    #: position that page handed out, or an emit quoting the source. Serving is not reading: an answer can be lost on
    #: the way (too large for the client, a dropped call), and only a received read counts as learned. Existing rows
    #: (read before receipts were kept) count as received.
    received = models.BooleanField(default=True)
    #: How far the run is known to have got (`through` when it last acknowledged); a re-read resumes from here.
    received_through = models.IntegerField(null=True, blank=True)
    #: The position (`next_after`, `next_index`) of the page that last served it: passing it back acknowledges it.
    page_after = models.IntegerField(null=True, blank=True)
    page_index = models.IntegerField(null=True, blank=True)
    #: While not `received`: why (`reading.WAITING` and the rest). Empty: received, or served before this was kept.
    unconfirmed = models.CharField(max_length=20, blank=True, default="", db_default="")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["run", "source"], name="brain_run_reads_once")]


class BrainAudit(models.Model):
    """One randomly drawn item its labeller, an agent, judges blind, so Brain is measured on a sample nobody chose
    (`apps/brain/audits.py`, which says what is drawn, asked and hidden; `progress` reads the answers). `week` is the
    Monday of the week its round asks about, and `before` marks the ones drawn from the weeks before that. `frame` and
    `drawn` are the size of the population it was drawn from and of the draw. The finding's stated `confidence` is kept
    here and never sent to the labeller."""

    FINDING, SESSION = "finding", "session"
    KIND_CHOICES = [(FINDING, "A finding"), (SESSION, "A session")]
    #: A finding audit's verdicts, and a session audit's.
    RIGHT, WRONG, UNSURE = "right", "wrong", "unsure"
    ISSUES, NONE = "issues", "none"
    VERDICTS = (RIGHT, WRONG, UNSURE, ISSUES, NONE)

    capability = models.ForeignKey(BrainCapability, on_delete=models.CASCADE, related_name="audits")
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    #: The target it was drawn for: each target draws its own week (several of one learner can share a workspace).
    target = models.ForeignKey("brain.BrainTarget", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    kind = models.CharField(max_length=8, choices=KIND_CHOICES)
    output = models.ForeignKey(BrainOutput, null=True, blank=True, on_delete=models.CASCADE, related_name="audits")
    source = models.ForeignKey(BrainSource, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    labeller = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    week = models.DateField()
    before = models.BooleanField(default=False, db_default=False)
    frame = models.PositiveIntegerField()
    drawn = models.PositiveIntegerField()
    confidence = models.FloatField(null=True, blank=True)
    #: Unused since rounds: what the learner found is matched after the label (`audits.match`). Migrations are additive.
    learner_types = models.JSONField(default=list, blank=True)
    #: What the label said beyond its verdict: a finding's `cause` and `fix`; a session's `issues` (how many), `read`
    #: (whether the learner had read it in time) and `caught` (how many of them it had found too).
    answers = models.JSONField(default=dict, blank=True, db_default={})
    verdict = models.CharField(max_length=8, blank=True, default="")
    issue_types = models.JSONField(default=list, blank=True)
    labelled_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["labeller", "labelled_at"], name="brain_audit_by_labeller")]
        constraints = [
            models.UniqueConstraint(fields=["kind", "output", "labeller"], condition=models.Q(kind="finding"),
                                    name="brain_audit_finding_once"),
            models.UniqueConstraint(fields=["kind", "source", "capability", "labeller"],
                                    condition=models.Q(kind="session"), name="brain_audit_session_once"),
        ]


class BrainTriage(models.Model):
    """A cheap verdict on how worth reading a due source is (`triage`): counts of friction in what a learner's view
    of it holds past where the read would start, and a score and reason built from them. Never a word of the session.
    Kept per (source, view, the row a read starts after, the last row it ends at, `version`): a re-ask for the same
    range costs one lookup, and a session that grew, or a change in how verdicts are made, is a new row."""

    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="+")
    view = models.CharField(max_length=16)
    #: The row a read starts after (`reading.resume_after`), -1 for the whole session.
    after = models.IntegerField()
    #: The session's last row when judged (-1: none).
    upto = models.IntegerField()
    version = models.PositiveSmallIntegerField()
    score = models.IntegerField()
    signals = models.JSONField(default=dict)
    reason = models.CharField(max_length=200, blank=True, default="")
    made_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["source", "view", "after", "upto", "version"],
                                               name="brain_triage_once")]


class RederiveRequest(models.Model):
    """An output derived from several sources lost one: it is marked `stale` (hidden, words emptied) and asks to
    be derived again from what is left. The next run of its feature for its subject reads those sources again
    (`reading.candidates`), and a clean end of that run closes the request (`runs.finish`, `done_at`)."""

    output = models.ForeignKey(BrainOutput, on_delete=models.CASCADE, related_name="rederive_requests")
    reason = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["output"], condition=models.Q(done_at__isnull=True),
                                               name="brain_one_open_rederive")]


class RevocationNotice(models.Model):
    """What a learner that holds something derived from `source` is told when it goes: the source is
    removed, so what came from it is to be dropped. One per (learner, source); served to the learner's next
    run with its first `brain_read` (`reading.read_next`, `revoked`), which sets `delivered_at`."""

    capability_slug = models.CharField(max_length=64)
    source = models.ForeignKey(BrainSource, on_delete=models.CASCADE, related_name="revocations")
    reason = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["capability_slug", "source"], name="brain_one_revocation")]


class DisclosureDay(models.Model):
    """A person's disclosure summary, one row per (person, learner, day): how many times what they said was
    read and how many of their sources it covered. Compacted from the raw `brain.read` events
    (`disclosure.compact`) and recomputable from them; ids and counts only, never a word."""

    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    capability_slug = models.CharField(max_length=64)
    day = models.DateField()
    reads = models.PositiveIntegerField(default=0)
    sources = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["person", "capability_slug", "day"], name="brain_disclosure_one")]


class WorkspaceLearningReads(models.Model):
    """"Learning reads" for one workspace: whether learners may read its sessions at all. No row means unset, which
    inherits from the nearest ancestor that sets it, and off at the root (`learning_reads.effective`). Set on the
    workspace's brain page by its owners and admins (or an ancestor's), each change audited
    (`api_admin.set_learning_reads`)."""

    workspace = models.OneToOneField("workspaces.Workspace", on_delete=models.CASCADE, primary_key=True,
                                     related_name="learning_reads")
    on = models.BooleanField()
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)


class BrainPace(models.Model):
    """How hard learning works in one workspace, chosen by its owners and admins until a date (`pace`). No row, or a date
    that passed: the level its fixes earn (`autonomy.level`)."""

    workspace = models.OneToOneField("workspaces.Workspace", on_delete=models.CASCADE, primary_key=True,
                                     related_name="brain_pace")
    #: The name of one of `autonomy.LEVELS`.
    level = models.CharField(max_length=20)
    until = models.DateTimeField()
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)


class BrainRunArtifact(models.Model):
    """Something a learning run's turn made in canopy-web, or reported making outside it (a PR, an issue, a link).
    Recorded by the server from the turn's own credential (`lineage`), never by the skill, with `OutputLineage`
    (`output_kind` `brain.artifact`) to every source the run had read when it was made. When a removal reaches one of
    those sources, the cascade WITHDRAWS what canopy can undo (a task, a draft) and FLAGS what it cannot (a sent email, a
    pull request): flagged, it is listed on its workspace's brain page and raised to its owner (the person the run
    answered to) until they acknowledge it (`alerts_removal`). Ids and a link only, never a word of what it says."""

    LIVE, WITHDRAWN, FLAGGED = "live", "withdrawn", "flagged"
    STATE_CHOICES = [(LIVE, "Live"), (WITHDRAWN, "Withdrawn"), (FLAGGED, "Flagged")]

    run = models.ForeignKey(BrainRun, on_delete=models.CASCADE, related_name="artifacts")
    #: `<app_label>.<model>` for a row canopy-web holds, else `link` (`github.pull`, `github.issue` for those).
    kind = models.CharField(max_length=80)
    #: The row's pk, or the URL.
    ref = models.CharField(max_length=500)
    #: Where it shows: the row's own workspace when it has one, else the run's.
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    #: Whom a flag is raised to: the person the run answered to.
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="+")
    state = models.CharField(max_length=10, choices=STATE_CHOICES, default=LIVE)
    #: Why it was withdrawn or flagged (`cascade.removed_reason`), in words.
    reason = models.CharField(max_length=200, blank=True, default="")
    changed_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    acknowledged_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                        related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["run", "kind", "ref"], name="brain_artifact_one")]
        indexes = [models.Index(fields=["workspace", "state"], name="brain_artifact_by_ws")]


class KnowledgeEntity(models.Model):
    """A thing canopy knows about: a person, an agent, a project, a repo, a problem, a change (`knowledge.vocabulary`).
    One row per (namespace, type, key), across workspaces (an agent or a repo is one thing wherever it is seen); `key` is
    the thing's canonical id (`ada`, `canopy-web`, `output:41`). An entity is never read by itself: it is reached through
    a fact the reader may see, and the fact carries the workspace. A name is stored only for a thing whose name is a canopy record or an identifier (an agent, a repo, a
    change's URL); a thing Brain derived (a problem, a practice) has none here, its words are its output's, shown
    through the output's own rule. `merged_into` says two keys are one thing (entity resolution)."""

    #: `canopy` for what core Brain knows; `agent:<slug>` for an agent's own lessons.
    namespace = models.CharField(max_length=80, default="canopy", db_default="canopy")
    type = models.CharField(max_length=24)
    key = models.CharField(max_length=500)
    name = models.CharField(max_length=300, blank=True, default="")
    merged_into = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="aliases")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["namespace", "type", "key"], name="knowledge_entity_one")]
        indexes = [models.Index(fields=["type", "key"], name="knowledge_entity_by_type")]


class KnowledgeAssertion(models.Model):
    """One typed fact: `subject` `predicate` `object` (another entity) or `value` (a small literal), bitemporal.

    `valid_from`/`valid_to` are when it was true in the world; `recorded_at`/`superseded_at` when canopy believed it. A
    change in the world closes `valid_to`; a correction (canopy was wrong) sets `superseded_at`. Nothing is overwritten,
    so "what did canopy know on the 3rd" is a query (`as_of`). Holds no words from a session: who may read it is the
    union of its evidence's own rules (`KnowledgeEvidence`), checked at every read, and it goes when its evidence goes
    (`state`, kept by `knowledge.project`)."""

    ACTIVE, WITHDRAWN, STALE = "active", "withdrawn", "stale"
    UNVERIFIED, CONFIRMED, REFUTED = "unverified", "confirmed", "refuted"
    #: How it was made, in HCP's `declarationType` words: a person or agent said it of itself, a model concluded it, a
    #: record or a person other than its subject asserted it.
    DECLARED, INFERRED, ATTESTED = "declared", "inferred", "attested"
    BASES = (DECLARED, INFERRED, ATTESTED)

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    namespace = models.CharField(max_length=80, default="canopy", db_default="canopy")
    subject = models.ForeignKey(KnowledgeEntity, on_delete=models.CASCADE, related_name="facts")
    predicate = models.CharField(max_length=32)
    object = models.ForeignKey(KnowledgeEntity, null=True, blank=True, on_delete=models.CASCADE,
                               related_name="facts_in")
    value = models.JSONField(default=dict, blank=True, db_default={})
    confidence = models.FloatField(null=True, blank=True)
    #: A person's or an audit's verdict on it (`knowledge.project`: a finding accepted or done is confirmed, dismissed
    #: refuted; an audit label later).
    verification = models.CharField(max_length=12, default=UNVERIFIED, db_default=UNVERIFIED)
    basis = models.CharField(max_length=10, default=INFERRED, db_default=INFERRED)
    state = models.CharField(max_length=12, default=ACTIVE, db_default=ACTIVE)
    valid_from = models.DateTimeField()
    valid_to = models.DateTimeField(null=True, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now)
    superseded_at = models.DateTimeField(null=True, blank=True)
    #: What projected it (`output:41`, `project:7`): reconciling that origin again replaces what it no longer says.
    origin = models.CharField(max_length=64)
    #: sha256 of (namespace, subject, predicate, object, value): the identity a reconcile matches on.
    fingerprint = models.CharField(max_length=64)

    class Meta:
        indexes = [
            models.Index(fields=["subject", "predicate"], name="knowledge_fact_by_subject",
                         condition=models.Q(superseded_at__isnull=True)),
            models.Index(fields=["object", "predicate"], name="knowledge_fact_by_object",
                         condition=models.Q(superseded_at__isnull=True)),
            models.Index(fields=["origin"], name="knowledge_fact_by_origin"),
            models.Index(fields=["workspace", "namespace", "predicate"], name="knowledge_fact_by_ws"),
        ]


class KnowledgeEvidence(models.Model):
    """Why canopy believes an assertion, and so who may read it: a Brain output (read by `outputs.visible_to`), a
    project's record (read by whoever may read the project), a workspace's record (its members), or one version of a
    person's HCP entry (read only by that person: narrower than HCP's own grants). Exactly one."""

    OUTPUT, PROJECT, WORKSPACE, HCP_ENTRY = "output", "project", "workspace", "hcp_entry"

    assertion = models.ForeignKey(KnowledgeAssertion, on_delete=models.CASCADE, related_name="evidence")
    kind = models.CharField(max_length=12)
    output = models.ForeignKey(BrainOutput, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    project = models.ForeignKey("agents.AgentProject", null=True, blank=True, on_delete=models.CASCADE,
                                related_name="+")
    record_workspace = models.ForeignKey("workspaces.Workspace", null=True, blank=True, on_delete=models.CASCADE,
                                         related_name="+")
    hcp_entry = models.ForeignKey("contacts.PersonFact", null=True, blank=True, on_delete=models.CASCADE,
                                  related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(kind="output", output__isnull=False, project__isnull=True,
                                    record_workspace__isnull=True, hcp_entry__isnull=True)
                           | models.Q(kind="project", project__isnull=False, output__isnull=True,
                                      record_workspace__isnull=True, hcp_entry__isnull=True)
                           | models.Q(kind="workspace", record_workspace__isnull=False, output__isnull=True,
                                      project__isnull=True, hcp_entry__isnull=True)
                           | models.Q(kind="hcp_entry", hcp_entry__isnull=False, output__isnull=True,
                                      project__isnull=True, record_workspace__isnull=True)),
                name="knowledge_evidence_names_one"),
            models.UniqueConstraint(fields=["assertion", "kind", "output", "project", "record_workspace", "hcp_entry"],
                                    name="knowledge_evidence_one", nulls_distinct=False),
        ]
        indexes = [models.Index(fields=["output"], name="knowledge_evidence_by_output"),
                   models.Index(fields=["project"], name="knowledge_evidence_by_project")]


class KnowledgeProposal(models.Model):
    """Something the consolidation pass (`knowledge.consolidate`) thinks a person should decide, never acted on by itself:
    two problems that look like one (`merge`), or two facts that cannot both hold (`contradiction`: a problem fixed that
    came back; a lesson an agent took up whose problem came back). Deterministic, with its reasons as ids and scores; a
    rejected one is never proposed again."""

    MERGE, CONTRADICTION = "merge", "contradiction"
    OPEN, ACCEPTED, REJECTED = "open", "accepted", "rejected"

    kind = models.CharField(max_length=16)
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    subject = models.ForeignKey(KnowledgeEntity, on_delete=models.CASCADE, related_name="+")
    other = models.ForeignKey(KnowledgeEntity, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    #: Why, as closed words, ids and scores (`what`, `score`, `shared`): never a title.
    reason = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=10, default=OPEN)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "subject", "other"], name="knowledge_proposal_one",
                                               nulls_distinct=False)]
        indexes = [models.Index(fields=["workspace", "state"], name="knowledge_proposal_by_ws")]
