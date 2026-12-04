"""What happens to recipes: versions, starting and copying runs, the prompt a run gets.

Who may do any of it is `access.py`; the routes (`api.py`) ask it first.
"""
from __future__ import annotations

import datetime as dt
import re

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.agent_runs.documents import next_ext_id
from apps.agent_runs.models import AgentRun, AgentRunArtifact

from .models import RUN_KIND, Recipe, RecipeRun, RecipeVersion

#: What the composed prompt says before the earlier runs a `builds_on` run is given.
BUILDS_ON_HEADING = "## Earlier runs to build on"
BUILDS_ON_RULE = "Extend and correct these; do not repeat them."
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_.-]*)\s*\}\}")


class RecipeError(ValueError):
    """A request the recipe's own state refuses (the route's 422)."""


# ---- versions ---------------------------------------------------------------


def add_version(recipe: Recipe, *, prompt: str, request_template: str = "", changes: str = "",
                by=None) -> RecipeVersion:
    """The next number, 1..n, append-only. Two writers racing get consecutive numbers."""
    for _attempt in range(5):
        try:
            with transaction.atomic():
                Recipe.objects.select_for_update().filter(pk=recipe.pk).first()
                top = recipe.versions.aggregate(n=Max("number"))["n"] or 0
                return RecipeVersion.objects.create(recipe=recipe, number=top + 1, prompt=prompt,
                                                    request_template=request_template, changes=changes, created_by=by)
        except IntegrityError:
            continue
    raise RecipeError("could not number the version after five attempts; retry")


def version_named(recipe: Recipe, number: int | str | None) -> RecipeVersion:
    """`number`, or the newest for None / "latest"."""
    qs = recipe.versions.all()
    if number in (None, "", "latest"):
        version = qs.order_by("-number").first()
        if version is None:
            raise RecipeError(f"recipe '{recipe.slug}' has no version yet: add one first")
        return version
    try:
        return qs.get(number=int(number))
    except (RecipeVersion.DoesNotExist, ValueError):
        raise RecipeError(f"recipe '{recipe.slug}' has no version {number}") from None


# ---- the prompt a run gets --------------------------------------------------


def render(template: str, inputs: dict) -> str:
    """`{{name}}` placeholders filled from `inputs`; a name with no input stays as written."""
    def fill(m):
        key = m.group(1)
        return str(inputs[key]) if key in inputs else m.group(0)

    return _PLACEHOLDER.sub(fill, template or "")


def _earlier_section(earlier: list[RecipeRun]) -> str:
    lines = [BUILDS_ON_HEADING, "", BUILDS_ON_RULE, ""]
    artifacts: dict[int, list[AgentRunArtifact]] = {}
    for a in (AgentRunArtifact.objects.filter(step__run__in=[r.agent_run_id for r in earlier])
              .select_related("step").order_by("step__ordinal", "id")):
        artifacts.setdefault(a.step.run_id, []).append(a)
    for run in earlier:
        lines.append(f"### {run.agent_run.ext_id} (version {run.version.number})")
        made = artifacts.get(run.agent_run_id, [])
        if made:
            lines.append("Artifacts:")
            lines += [f"- {a.name}: {a.url}" if a.url else f"- {a.name}" for a in made]
        else:
            lines.append("Artifacts: none recorded.")
        lines.append(f"Diagnosis: {run.diagnosis.strip() or 'none recorded.'}")
        if run.next_change.strip():
            lines.append(f"Next change: {run.next_change.strip()}")
        lines.append("")
    return "\n".join(lines).rstrip()


def compose_prompt(version: RecipeVersion, inputs: dict, earlier: list[RecipeRun]) -> str:
    """The version's prompt rendered with `inputs`, and for a run that builds on
    earlier ones a section listing each one's artifacts and diagnosis. A fresh run
    (`earlier` empty) gets nothing from any earlier run."""
    body = render(version.prompt, inputs)
    if not earlier:
        return body
    return f"{body.rstrip()}\n\n{_earlier_section(earlier)}\n"


def dispatch_prompt(run: RecipeRun) -> str:
    """What the agent's turn is told: which run it is, how to record it, then the prompt."""
    recipe = run.recipe
    skill = f" Use the `{recipe.skill}` skill." if recipe.skill else ""
    return (
        f"Run recipe `{recipe.slug}` version {run.version.number} as recipe run `{run.agent_run.ext_id}`.{skill}\n"
        f"Record it as you go with `recipes_run_update` (ext_id `{run.agent_run.ext_id}`): its steps, "
        "the artifacts you make, the skills each unit used (`units`), and at the end your "
        "`diagnosis`, `next_change` and `headline`.\n\n"
        f"{run.prompt}"
    )


# ---- runs -------------------------------------------------------------------


def run_title(run: RecipeRun) -> str:
    """The run's own title, kept in its `AgentRun.label`. A run started with none carries
    the recipe's title there (what the generic run pages show), which is no title of its own."""
    label = (run.agent_run.label or "").strip()
    return "" if label == run.recipe.title.strip() else label


def start_run(recipe: Recipe, *, version: RecipeVersion, agent, inputs: dict, start: str,
              builds_on: list[RecipeRun], request_as_sent: str, request_as_sent_by: str,
              delete_after: dt.datetime | None, by, forked_from: AgentRun | None = None,
              title: str = "", request_source: str = "", prompt: str | None = None) -> RecipeRun:
    """A new run: its `AgentRun` (kind `recipe`, ext_id `<slug>-YYYY-MM-DD-NNN`, minted
    race-safe) and its `RecipeRun`. `prompt`, when given, is the exact text the agent
    received; otherwise it is composed now from the version. `request_as_sent` is only
    ever a person's real message: nothing is filled in when there is none."""
    if start == RecipeRun.FRESH and builds_on:
        raise RecipeError("a fresh run builds on nothing: leave builds_on empty, or start builds_on")
    if start == RecipeRun.BUILDS_ON and not builds_on:
        raise RecipeError("a builds_on run names the earlier runs it builds on")
    if any(r.recipe_id != recipe.pk for r in builds_on):
        raise RecipeError("a run builds only on earlier runs of the same recipe")
    if version.recipe_id != recipe.pk:
        raise RecipeError("that version is another recipe's")
    if delete_after is None and recipe.default_retention_days:
        delete_after = timezone.now() + dt.timedelta(days=recipe.default_retention_days)
    exact = bool(prompt)
    if not exact:
        prompt = compose_prompt(version, inputs, builds_on)
    for _attempt in range(5):
        ext_id = next_ext_id(recipe.slug)
        try:
            with transaction.atomic():
                agent_run = AgentRun.objects.create(
                    agent=agent, project=recipe.project, kind=RUN_KIND, ext_id=ext_id, subject=recipe.slug,
                    label=title or recipe.title, mode=AgentRun.AUTO, status="running", forked_from=forked_from,
                )
                run = RecipeRun.objects.create(
                    agent_run=agent_run, recipe=recipe, version=version, prompt=prompt, prompt_exact=exact,
                    inputs=inputs, start=start, request_as_sent=request_as_sent,
                    request_as_sent_by=request_as_sent_by if request_as_sent else "",
                    request_source=request_source if request_as_sent else "", delete_after=delete_after,
                    created_by=by if getattr(by, "is_authenticated", False) else None,
                )
                if builds_on:
                    run.builds_on.set(builds_on)
        except IntegrityError:
            continue  # raced another minter for the same sequence
        return run
    raise RecipeError("could not mint a run id after five attempts; retry")


def delete_run(run: RecipeRun) -> None:
    """The run and its AgentRun (steps, artifacts, verdicts). Artifacts outside canopy are untouched."""
    run.agent_run.delete()


def delete_recipe(recipe: Recipe) -> None:
    """The recipe, its versions and every run with its AgentRun."""
    with transaction.atomic():
        AgentRun.objects.filter(recipe_run__recipe=recipe).delete()
        recipe.delete()
