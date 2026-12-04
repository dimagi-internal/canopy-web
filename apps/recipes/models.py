"""Recipes: one-off AI work made repeatable.

A **recipe** is a one-shot prompt plus how to judge a run of it: what a run is
scored against (`reference`, never ground truth), which numbers to read
(`metrics`), and what it was captured from (`made_from`). Its prompt is
versioned (`RecipeVersion`, append-only), and each attempt is a `RecipeRun`
over an `agent_runs.AgentRun` (`kind="recipe"`) — so a run's steps, artifacts
and verdicts are the agent-run read model, never a second copy of it.

Who may read or change a recipe is decided in one place, `access.py`; the scope
columns here only say WHICH list it reads (`access_scope`: the workspace's
members, a project's readers, or an agent's access list).

Framework tier (L2 features): imports `agents`, `agent_runs`, `harness`,
`workspaces`; never a product app (ARCHITECTURE.md).
"""
from __future__ import annotations

import secrets

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

from apps.agent_runs.models import AgentRun
from apps.agents.models import Agent, AgentProject

#: `AgentRun.kind` of a recipe run.
RUN_KIND = "recipe"


def drop_or_unset_agent(collector, field, sub_objs, using):
    """`Recipe.agent`'s on_delete. A recipe whose ACCESS is the agent's list goes
    with the agent (nobody is left to read it); one that only named the agent as
    the default runner keeps going with none. A plain SET_NULL would break the
    scope check constraint, and CASCADE would delete a workspace's recipes because
    their default agent was removed."""
    scoped = [r for r in sub_objs if r.access_scope == Recipe.AGENT]
    rest = [r for r in sub_objs if r.access_scope != Recipe.AGENT]
    if scoped:
        models.CASCADE(collector, field, scoped, using)
    if rest:
        models.SET_NULL(collector, field, rest, using)


class Recipe(models.Model):
    """A one-shot prompt and how to judge a run of it, owned by a workspace."""

    WORKSPACE, PROJECT, AGENT = "workspace", "project", "agent"
    SCOPE_CHOICES = [(WORKSPACE, "Workspace"), (PROJECT, "Project"), (AGENT, "Agent")]

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="recipes")
    slug = models.SlugField(max_length=80)
    title = models.CharField(max_length=200)
    purpose = models.CharField(max_length=300, blank=True, default="", help_text="One plain line.")
    #: Where the work stands now, in a few plain sentences (the recipe page's "Where it stands").
    standing = models.TextField(blank=True, default="", db_default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="recipes_created")
    access_scope = models.CharField(max_length=10, choices=SCOPE_CHOICES, default=WORKSPACE)
    #: Set exactly when `access_scope` is `project`: whose readers may read it.
    project = models.ForeignKey(AgentProject, null=True, blank=True, on_delete=models.CASCADE,
                                related_name="recipes")
    #: Required when `access_scope` is `agent` (its access list decides); otherwise
    #: optional, the agent a run goes to when the caller names none.
    agent = models.ForeignKey(Agent, null=True, blank=True, on_delete=drop_or_unset_agent,
                              related_name="recipes")
    skill = models.CharField(max_length=200, blank=True, default="", help_text='e.g. "ace:rfi-outreach-list".')
    reference = models.JSONField(default=dict, blank=True,
                                 help_text="What a run is scored against. A reference, not ground truth.")
    #: The numbers a run is read by, in display order: a name, or an object with `key` and
    #: optionally `label`, `format` (`schemas.METRIC_FORMATS`), `hint`, `higher_is_better`
    #: and any other keys a capture keeps (`question`, `tool`).
    metrics = models.JSONField(default=list, blank=True)
    made_from = models.JSONField(default=dict, blank=True,
                                 help_text="Capture evidence: artifact, sessions, timeline, rules from corrections.")
    default_retention_days = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["workspace_id", "slug"]
        constraints = [
            models.UniqueConstraint(fields=["workspace", "slug"], name="recipes_recipe_slug_per_workspace"),
            models.CheckConstraint(
                condition=(Q(access_scope="workspace", project__isnull=True)
                           | Q(access_scope="project", project__isnull=False)
                           | Q(access_scope="agent", project__isnull=True, agent__isnull=False)),
                name="recipes_recipe_scope_names_its_list",
            ),
        ]

    def __str__(self) -> str:
        return f"recipe:{self.workspace_id}/{self.slug}"

    def clean(self) -> None:
        """The scope names its list, and that list is in this recipe's tenant tree."""
        from apps.workspaces import services as wsvc  # noqa: PLC0415 — models load before services

        errors: dict[str, str] = {}
        if self.access_scope == self.PROJECT and self.project_id is None:
            errors["project"] = "a recipe scoped to a project names the project"
        if self.access_scope != self.PROJECT and self.project_id is not None:
            errors["project"] = "only a recipe scoped to a project names one"
        if self.access_scope == self.AGENT and self.agent_id is None:
            errors["agent"] = "a recipe scoped to an agent names the agent"
        homes = {}
        if self.project_id is not None:
            homes["project"] = self.project.workspace_id
        if self.agent_id is not None:
            homes["agent"] = self.agent.workspace_id
        if homes and self.workspace_id:
            roots = wsvc.tree_roots({self.workspace_id, *homes.values()})
            for name, home in homes.items():
                if roots.get(home) != roots.get(self.workspace_id):
                    errors.setdefault(name, f"the {name} is in another organisation than the recipe")
        if errors:
            raise ValidationError(errors)


class RecipeVersion(models.Model):
    """One version of a recipe's prompt. Append-only: a change is a new number."""

    recipe = models.ForeignKey(Recipe, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    prompt = models.TextField(help_text="The engineered one-shot prompt.")
    request_template = models.TextField(blank=True, default="",
                                    help_text="The plain-language request a person would send.")
    changes = models.TextField(blank=True, default="", help_text="What changed and why, with numbers.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["recipe", "number"]
        constraints = [
            models.UniqueConstraint(fields=["recipe", "number"], name="recipes_version_number_per_recipe"),
            models.CheckConstraint(condition=Q(number__gte=1), name="recipes_version_number_from_one"),
        ]

    def __str__(self) -> str:
        return f"recipe-version:{self.recipe_id}:v{self.number}"

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("a recipe version is append-only: add a new version instead")
        return super().save(*args, **kwargs)


class RecipeRun(models.Model):
    """One attempt at a recipe. Its steps, artifacts, verdicts and state are its
    `AgentRun`'s; this row holds what only a recipe run has."""

    FRESH, BUILDS_ON = "fresh", "builds_on"
    START_CHOICES = [(FRESH, "Fresh"), (BUILDS_ON, "Builds on earlier runs")]

    agent_run = models.OneToOneField(AgentRun, on_delete=models.CASCADE, related_name="recipe_run")
    recipe = models.ForeignKey(Recipe, on_delete=models.CASCADE, related_name="runs")
    version = models.ForeignKey(RecipeVersion, on_delete=models.RESTRICT, related_name="runs")
    #: The prompt this run was given. Exactly the text sent when `prompt_exact` (written by
    #: whoever recorded the run, or the turn a dispatch queued); otherwise composed from its
    #: version with `inputs` and the earlier runs it builds on (`services.compose_prompt`).
    prompt = models.TextField(blank=True, default="")
    prompt_exact = models.BooleanField(default=False, db_default=False)
    #: The person's own message, verbatim; blank when no person's message was recorded.
    request_as_sent = models.TextField(blank=True, default="")
    request_as_sent_by = models.CharField(max_length=200, blank=True, default="")
    #: Where and when it was sent, in a few words ("Slack DM to ACE, 3 Dec 2026").
    request_source = models.CharField(max_length=300, blank=True, default="", db_default="")
    inputs = models.JSONField(default=dict, blank=True)
    start = models.CharField(max_length=10, choices=START_CHOICES, default=FRESH)
    builds_on = models.ManyToManyField("self", symmetrical=False, blank=True, related_name="built_upon_by")
    #: Per unit of work: {unit, session_id, skills: [{name, n}], note, prompt} (`prompt`: the
    #: exact text that unit's agent received).
    units = models.JSONField(default=list, blank=True)
    diagnosis = models.TextField(blank=True, default="")
    next_change = models.TextField(blank=True, default="")
    #: Small numbers for the run strip.
    headline = models.JSONField(default=dict, blank=True)
    delete_after = models.DateTimeField(null=True, blank=True, db_index=True)
    share_token = models.CharField(max_length=64, null=True, blank=True, unique=True)
    #: The turn that was queued to run it, when it was dispatched from canopy.
    turn = models.ForeignKey("harness.Turn", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["recipe", "-created_at"])]

    def __str__(self) -> str:
        return f"recipe-run:{self.agent_run.ext_id}"

    def rotate_share_token(self) -> str:
        """A fresh token, killing every link made with the old one."""
        self.share_token = secrets.token_urlsafe(24)
        self.save(update_fields=["share_token", "updated_at"])
        return self.share_token
