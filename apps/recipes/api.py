"""`/api/recipes/` — recipes, their versions, and their runs (tenant form `/api/w/{ws}/recipes/…`).

Who may call what is `access.py` (each route asks it; an unreadable recipe or
run is a 404). A run's steps, artifacts and verdicts are its `AgentRun`'s,
written through the agent-run store. Every route is also an MCP tool, named by
its view (`recipes_*`), except the anonymous share read.
"""
from __future__ import annotations

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, OuterRef, Subquery
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status
from ninja.errors import HttpError

from apps.agent_runs.models import AgentRun
from apps.agent_runs.stores import DbRunStore
from apps.agents.gates import agent_for_read, agent_for_work, project_ws_or_404
from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.workspaces import links
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from . import access, services
from .models import Recipe, RecipeRun
from .schemas import (
    RESERVED_SLUGS,
    RecipeCreateIn,
    RecipeDetailOut,
    RecipeLastRunOut,
    RecipeOut,
    RecipePatch,
    RecipeRunCopyIn,
    RecipeRunOut,
    RecipeRunPatch,
    RecipeRunSharedOut,
    RecipeRunShareIn,
    RecipeRunShareOut,
    RecipeRunStartIn,
    RecipeRunSummaryOut,
    RecipeVersionIn,
    RecipeVersionOut,
    SharedUnit,
    SkillUse,
)

router = Router(auth=session_auth, tags=["recipes"])

RUNNING = "running"


# ---- shaping ----------------------------------------------------------------


def _email(user) -> str:
    return (getattr(user, "email", "") or "") if user is not None else ""


def _version_out(v) -> RecipeVersionOut:
    return RecipeVersionOut(number=v.number, prompt=v.prompt, request_template=v.request_template, changes=v.changes,
                            created_by=_email(v.created_by), created_at=v.created_at)


def _run_tallies(recipes: list[Recipe]) -> dict[int, tuple[int, RecipeLastRunOut | None]]:
    """Each recipe's run count and newest run, read in two queries for the whole list."""
    ids = [r.pk for r in recipes]
    if not ids:
        return {}
    newest = Subquery(RecipeRun.objects.filter(recipe=OuterRef("pk")).order_by("-created_at", "-pk")
                      .values("pk")[:1])
    rows = list(Recipe.objects.filter(pk__in=ids).annotate(n=Count("runs"), newest=newest)
                .values_list("pk", "n", "newest"))
    last = {run.pk: run for run in RecipeRun.objects.select_related("agent_run", "recipe", "version")
            .filter(pk__in=[pk for _, _, pk in rows if pk])}
    out: dict[int, tuple[int, RecipeLastRunOut | None]] = {}
    for pk, n, newest_pk in rows:
        run = last.get(newest_pk)
        out[pk] = (n, RecipeLastRunOut(ext_id=run.agent_run.ext_id or "", title=services.run_title(run),
                                       version=run.version.number, status=run.agent_run.status or RUNNING,
                                       headline=run.headline or {}, created_at=run.created_at)
                   if run is not None else None)
    return out


def _recipe_out(request, r: Recipe, *, detail: bool = False, tally=None):
    versions = list(r.versions.all()) if detail else None
    latest = (versions[-1].number if versions else None) if detail else \
        r.versions.order_by("-number").values_list("number", flat=True).first()
    run_count, last_run = tally if tally is not None else _run_tallies([r]).get(r.pk, (0, None))
    user = access._user(request)
    data = dict(
        workspace=r.workspace_id, slug=r.slug, title=r.title, purpose=r.purpose, standing=r.standing,
        access_scope=r.access_scope,
        project=r.project.address if r.project_id else None, agent=r.agent.slug if r.agent_id else None,
        skill=r.skill, reference=r.reference or {}, metrics=r.metrics or [], made_from=r.made_from or {},
        default_retention_days=r.default_retention_days, latest_version=latest,
        created_by=_email(r.created_by), created_at=r.created_at, updated_at=r.updated_at,
        may_write=access.may_write(user, r), may_delete=access.may_delete(user, r),
        run_count=run_count, last_run=last_run,
    )
    if detail:
        return RecipeDetailOut(**data, versions=[_version_out(v) for v in versions])
    return RecipeOut(**data)


def _skills(units: list) -> list[SkillUse]:
    """Each skill a run's units used, summed: the run strip's "skills" line."""
    totals: dict[str, int] = {}
    for u in units or []:
        for s in (u.get("skills") or []):
            name = str(s.get("name") or "").strip()
            if name:
                totals[name] = totals.get(name, 0) + int(s.get("n") or 1)
    return [SkillUse(name=k, n=v) for k, v in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))]


def _first_line(*texts: str, limit: int = 200) -> str:
    for text in texts:
        line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def _run_fields(run: RecipeRun) -> dict:
    ar = run.agent_run
    return dict(
        ext_id=ar.ext_id or "", title=services.run_title(run), workspace=run.recipe.workspace_id,
        recipe=run.recipe.slug,
        version=run.version.number, agent=ar.agent.slug, start=run.start,
        builds_on=sorted(run.builds_on.values_list("agent_run__ext_id", flat=True)),
        forked_from=ar.forked_from.ext_id if ar.forked_from_id and ar.forked_from else None,
        request_as_sent=run.request_as_sent, request_as_sent_by=run.request_as_sent_by,
        request_source=run.request_source, status=ar.status or RUNNING, headline=run.headline or {},
        summary_line=_first_line(run.diagnosis, run.next_change), next_change=run.next_change,
        skills=_skills(run.units), delete_after=run.delete_after,
        shared=bool(run.share_token), turn_id=str(run.turn_id) if run.turn_id else None,
        created_by=_email(run.created_by), created_at=run.created_at, updated_at=run.updated_at,
    )


def _run_summary(run: RecipeRun) -> RecipeRunSummaryOut:
    return RecipeRunSummaryOut(**_run_fields(run))


def _run_out(request, run: RecipeRun) -> RecipeRunOut:
    ar = run.agent_run
    user = access._user(request)
    writer = access.may_write_run(user, run)
    return RecipeRunOut(
        **_run_fields(run), inputs=run.inputs or {}, prompt=run.prompt, prompt_exact=run.prompt_exact,
        units=run.units or [], diagnosis=run.diagnosis, state=ar.state or {},
        state_version=ar.state_version, share_token=run.share_token if writer else None,
        may_write=writer, may_delete=access.may_delete(user, run.recipe, run),
        run=DbRunStore().get_run(ar.agent.slug, str(ar.pk)),
    )


def _share_out(run: RecipeRun) -> RecipeRunShareOut:
    if not run.share_token:
        return RecipeRunShareOut(shared=False)
    return RecipeRunShareOut(
        shared=True, share_token=run.share_token,
        api_url=links.public_url(f"/api/recipes/shared/{run.share_token}/?ws={run.recipe.workspace_id}"),
        page_url=links.scoped_url(run.recipe.workspace_id, f"/recipe-share/{run.share_token}"),
    )


# ---- resolving what a write names --------------------------------------------


def _project(request, workspace: str, ref: str):
    """A project by handle in the recipe's workspace, or by `<workspace>/<handle>`."""
    ws, _, handle = ref.rpartition("/")
    return project_ws_or_404(request, ws or workspace, handle)


def _apply_scope(request, recipe: Recipe, scope: str | None, project: str | None, agent: str | None) -> None:
    if scope is not None:
        recipe.access_scope = scope
    if project is not None:
        recipe.project = _project(request, recipe.workspace_id, project) if project else None
    if recipe.access_scope != Recipe.PROJECT:
        recipe.project = None
    if agent is not None:
        recipe.agent = agent_for_read(request, agent) if agent else None
    try:
        recipe.clean()
    except ValidationError as exc:
        raise HttpError(422, "; ".join(f"{k}: {' '.join(v)}" for k, v in exc.message_dict.items())) from None


def _runs_of(recipe: Recipe, ext_ids: list[str]) -> list[RecipeRun]:
    found = {r.agent_run.ext_id: r for r in RecipeRun.objects.select_related("agent_run", "version")
             .filter(recipe=recipe, agent_run__ext_id__in=ext_ids)}
    missing = [e for e in ext_ids if e not in found]
    if missing:
        raise HttpError(404, f"run(s) {', '.join(missing)} not found on recipe '{recipe.slug}'")
    return [found[e] for e in dict.fromkeys(ext_ids)]


def _run_agent(request, recipe: Recipe, named: str | None):
    """The agent a run goes to: the one named, else the recipe's. An agent-scoped
    recipe runs only on its own agent. Driving it is `agent.work` (or its own login)."""
    slug = named or (recipe.agent.slug if recipe.agent_id else "")
    if not slug:
        raise HttpError(422, f"recipe '{recipe.slug}' names no agent: say which agent runs it")
    if recipe.access_scope == Recipe.AGENT and slug != recipe.agent.slug:
        raise HttpError(422, f"recipe '{recipe.slug}' is scoped to agent {recipe.agent.slug}; it runs there")
    agent = agent_for_work(request, slug, allow_own_login=True,
                           forbidden="starting a recipe run on this agent requires the editor role or above")
    if not wsvc.same_space(agent.workspace_id, recipe.workspace_id):
        raise HttpError(422, f"agent {agent.slug} is in another organisation or team than recipe '{recipe.slug}'")
    return agent


# A placeholder for the gate check only; the real enqueue mints its own key.
_GATE_PROBE_KEY = "-".join(("recipe", "run"))


def _dispatch_gates(request, agent, asked: dict):
    """Exactly an agent turn's gates (`POST /api/harness/turns/`), before anything is written;
    `asked` is who the caller says owns the session it starts (an agent must say)."""
    from apps.canopy_sessions import ownership  # noqa: PLC0415 — only a dispatch needs it
    from apps.harness import clis, turn_gates  # noqa: PLC0415 — only a dispatch needs the harness
    from apps.harness.schemas import TurnIn  # noqa: PLC0415 — as above
    from apps.harness.session_ownership import own  # noqa: PLC0415 — as above

    turn_in = TurnIn(agent_slug=agent.slug, origin="api", idempotency_key=_GATE_PROBE_KEY)
    turn_gates.check_shape(turn_in)
    agent, workspace = turn_gates.resolve_target(request, turn_in)
    initiator = turn_gates.check_asker(request, turn_in, agent)
    if (refused := clis.refusal(agent, "")) is not None:
        raise HttpError(422, refused)
    declared = ownership.for_create(request.user, parent=None, asked=asked, unsaid=own(agent),
                                    workspace_slug=agent.workspace_id)
    return workspace, initiator, turn_in.routing, declared


def _enqueue(request, run: RecipeRun, workspace, initiator, routing, ownership) -> None:
    from apps.harness import services as harness  # noqa: PLC0415 — only a dispatch needs the harness
    from apps.harness.models import Turn  # noqa: PLC0415 — as above

    ext_id = run.agent_run.ext_id
    sent = services.dispatch_prompt(run)
    turn, _created = harness.enqueue_turn(
        agent=run.agent_run.agent, workspace=workspace, origin=Turn.ORIGIN_API,
        idempotency_key=f"recipe-run:{ext_id}", prompt=sent,
        origin_ref={"recipe_run": ext_id}, routing=routing, enqueued_by=request.user, initiator=initiator,
        ownership=ownership,
    )
    # What the turn was told is the run's exact prompt.
    run.turn, run.prompt, run.prompt_exact = turn, sent, True
    run.save(update_fields=["turn", "prompt", "prompt_exact", "updated_at"])


def _owned(payload) -> dict:
    from apps.canopy_sessions import ownership  # noqa: PLC0415 — only a dispatch needs it

    return ownership.requested(payload)


def _start(request, recipe: Recipe, *, version, agent_slug, inputs, start, builds_on, request_as_sent,
           request_as_sent_by, delete_after, dispatch, forked_from=None, title="", request_source="",
           prompt=None, owned: dict | None = None) -> RecipeRun:
    access.require_write(request, recipe)
    agent = _run_agent(request, recipe, agent_slug)
    gates = _dispatch_gates(request, agent, owned or {}) if dispatch else None
    try:
        with transaction.atomic():
            run = services.start_run(
                recipe, version=services.version_named(recipe, version), agent=agent, inputs=inputs,
                start=start, builds_on=builds_on, request_as_sent=request_as_sent,
                request_as_sent_by=request_as_sent_by, delete_after=delete_after, by=request.user,
                forked_from=forked_from, title=title, request_source=request_source, prompt=prompt,
            )
            if gates is not None:
                _enqueue(request, run, *gates)
    except services.RecipeError as exc:
        raise HttpError(422, str(exc)) from None
    return run


# ---- recipes ----------------------------------------------------------------


@router.get("/", response=list[RecipeOut], summary="List recipes")
@gate("member")  # narrowed per recipe by its access scope (`access.readable_q`)
def recipes_list(request: HttpRequest, scope: str | None = None, agent: str | None = None,
                 project: str | None = None) -> list[RecipeOut]:
    """The recipes the caller may read: a recipe scoped to a project shows only to its
    readers, one scoped to an agent only to those its access list lets in."""
    qs = (Recipe.objects.select_related("workspace", "project", "agent", "created_by")
          .filter(access.readable_q(request)))
    if scope:
        qs = qs.filter(access_scope=scope)
    if agent:
        qs = qs.filter(agent__slug=agent)
    if project:
        ws, _, handle = project.rpartition("/")
        qs = qs.filter(project__handle=handle, **({"project__workspace_id": ws} if ws else {}))
    recipes = list(qs.order_by("workspace_id", "slug"))
    tallies = _run_tallies(recipes)
    return [_recipe_out(request, r, tally=tallies.get(r.pk, (0, None))) for r in recipes]


@router.post("/", response={201: RecipeDetailOut, **refusals(409, 422)}, summary="Create a recipe")
@gate("content.write", "project-member", "agent-edit", kind="content")  # + the scope's own list (`access.may_write`)
def recipes_create(request: HttpRequest, payload: RecipeCreateIn) -> Status:
    """A recipe in the workspace the request names (`/api/w/{ws}/…`, or your only one).
    Scoped to a project, `project` names it and you must be on it; scoped to an agent,
    `agent` names it and you need write on it. A slug already used in the workspace is
    a 409; `runs` and `shared` are not slugs (422). `first_version` adds version 1."""
    ws = wsvc.creation_workspace(request)
    if ws is None:
        raise HttpError(422, wsvc.creation_refusal(request))
    if not perms.can(request.user, ws.slug, perms.CONTENT_WRITE):
        raise HttpError(403, f"creating a recipe needs the editor role in {ws.slug}")
    if payload.slug in RESERVED_SLUGS:
        raise HttpError(422, f"'{payload.slug}' is not a recipe slug: it names a route")
    recipe = Recipe(
        workspace=ws, slug=payload.slug, title=payload.title, purpose=payload.purpose, standing=payload.standing,
        skill=payload.skill,
        reference=payload.reference, metrics=payload.metrics, made_from=payload.made_from,
        default_retention_days=payload.default_retention_days, created_by=request.user,
    )
    _apply_scope(request, recipe, payload.access_scope, payload.project, payload.agent)
    access.require_write(request, recipe)
    try:
        with transaction.atomic():
            recipe.save()
            if payload.first_version is not None:
                services.add_version(recipe, by=request.user, **payload.first_version.model_dump())
    except IntegrityError:
        raise HttpError(409, f"recipe '{payload.slug}' already exists in {ws.slug}") from None
    return Status(201, _recipe_out(request, recipe, detail=True))


@router.get("/shared/{token}/", response=RecipeRunSharedOut, auth=None,
            summary="A shared recipe run's page (anonymous, by its share token)")
@gate("token-link")  # auth=None; the token is the capability for ONE run
def recipes_run_shared(request: HttpRequest, token: str, ws: str = "") -> RecipeRunSharedOut:
    """One run's page for whoever holds its share link: the request, steps, skills,
    artifacts, verdicts and diagnosis. Never a session, the run's state or its prompt.
    `ws` is the workspace the page's URL names; a run elsewhere, a wrong or revoked
    token, all 404."""
    if not token:
        raise HttpError(404, "not found")
    qs = RecipeRun.objects.select_related("recipe", "version", "agent_run", "agent_run__agent") \
        .filter(share_token=token)
    if ws:
        qs = qs.filter(recipe__workspace_id=ws)
    run = qs.first()
    if run is None:
        raise HttpError(404, "not found")
    ar = run.agent_run
    read = DbRunStore().get_run(ar.agent.slug, str(ar.pk))
    return RecipeRunSharedOut(
        workspace=run.recipe.workspace_id, recipe=run.recipe.slug, recipe_title=run.recipe.title,
        version=run.version.number, ext_id=ar.ext_id or "", title=services.run_title(run),
        request_as_sent=run.request_as_sent, request_as_sent_by=run.request_as_sent_by,
        request_source=run.request_source, status=ar.status or RUNNING, steps=read.steps,
        artifacts=read.artifacts, verdicts=read.verdicts, skills=_skills(run.units),
        units=[SharedUnit(unit=u.get("unit", ""), skills=u.get("skills") or [], note=u.get("note", ""))
               for u in run.units or []],
        diagnosis=run.diagnosis, next_change=run.next_change, headline=run.headline or {},
        metrics=run.recipe.metrics or [], created_at=run.created_at,
    )


# ---- runs (by ext_id, before the `/{slug}` routes) --------------------------


@router.get("/runs/{ext_id}/", response=RecipeRunOut, summary="Read a recipe run")
@gate("member")  # narrowed by its recipe's access scope (`access.run_or_404`)
def recipes_run_get(request: HttpRequest, ext_id: str) -> RecipeRunOut:
    """A run: the request as sent, the prompt it was given, its units and the skills they
    used, its steps, artifacts and verdicts (`run`), diagnosis and next change."""
    return _run_out(request, access.run_or_404(request, ext_id))


@router.patch("/runs/{ext_id}/", response={200: RecipeRunOut, **refusals(409)},
              summary="Record a recipe run's progress")
@gate("content.write", "project-member", "agent-edit", "agent-login", kind="content")  # `access.may_write_run`
def recipes_run_update(request: HttpRequest, ext_id: str, payload: RecipeRunPatch) -> RecipeRunOut:
    """What the agent running it (its own login) or anyone who may change the recipe
    records: its title, the person's request verbatim (`request_as_sent`, `request_source`),
    the exact `prompt` the agent received, units (each may carry its own exact `prompt`),
    diagnosis, next change, headline, the state document, and steps,
    artifacts and verdicts (upserted on the run's own steps). `base_version` other than
    the run's `state_version` is a 409; an artifact or verdict on a step the run does
    not have is a 404."""
    run = access.run_or_404(request, ext_id)
    access.require_write_run(request, run)
    store = DbRunStore()
    slug = run.agent_run.agent.slug
    with transaction.atomic():
        ar = AgentRun.objects.select_for_update().filter(pk=run.agent_run_id).get()
        if payload.state is not None:
            if payload.base_version is not None and payload.base_version != ar.state_version:
                raise HttpError(409, f"run '{ext_id}' is at state_version {ar.state_version}, "
                                     f"not {payload.base_version}")
            ar.state = payload.state
            ar.state_version += 1
        if payload.title is not None:
            ar.label = payload.title or run.recipe.title
        if payload.status is not None:
            ar.status = payload.status
            ar.completed_at = None if payload.status == RUNNING else (ar.completed_at or timezone.now())
        ar.save()
        for s in payload.steps:
            store.upsert_step(slug, str(ar.pk), s.key, title=s.title, ordinal=s.ordinal, status=s.status,
                              error=s.error)
        try:
            for a in payload.artifacts:
                store.record_artifact(slug, str(ar.pk), a.step_key, name=a.name, url=a.url,
                                      mime_type=a.mime_type, size=a.size, role=a.role)
            for v in payload.verdicts:
                store.record_verdict(slug, str(ar.pk), v.step_key, kind=v.kind, score=v.score,
                                     passed=v.passed, criteria=v.criteria, rationale=v.rationale)
        except ObjectDoesNotExist:
            raise HttpError(404, f"run '{ext_id}' has no such step: add it in `steps` first") from None
        fields = {k: getattr(payload, k) for k in ("request_as_sent", "request_as_sent_by", "request_source",
                                                   "diagnosis", "next_change", "headline")
                  if getattr(payload, k) is not None}
        if payload.prompt is not None:
            fields["prompt"], fields["prompt_exact"] = payload.prompt, bool(payload.prompt)
        if payload.units is not None:
            fields["units"] = [u.model_dump() for u in payload.units]
        if payload.delete_after is not None:
            fields["delete_after"] = payload.delete_after
        if payload.clear_delete_after:
            fields["delete_after"] = None
        for k, v in fields.items():
            setattr(run, k, v)
        run.save()
    run.agent_run = ar
    return _run_out(request, run)


@router.post("/runs/{ext_id}/copy", response={201: RecipeRunOut, **refusals(422)},
             summary="Copy a recipe run into a new attempt")
@gate("content.write", "project-member", "agent-edit", "agent.work", kind="content")  # + a turn's gates on dispatch
def recipes_run_copy(request: HttpRequest, ext_id: str, payload: RecipeRunCopyIn) -> Status:
    """A new attempt from run `ext_id`, on the same agent. `fresh` carries nothing of
    any earlier run (a clean test); `builds_on` feeds in the outputs and diagnoses of
    `builds_on` (default: the run copied), to extend and correct, not repeat. `version`
    is a number or `latest`; `request_as_sent` replaces the request, `inputs` override the
    copied run's; `title` names the new run. Its prompt is composed from the version.
    `dispatch` also queues a turn for the agent, under the same gates as any agent turn
    (a 403 or 422 from them writes nothing), `ownership` included."""
    source = access.run_or_404(request, ext_id)
    recipe = source.recipe
    builds = (payload.builds_on if payload.builds_on is not None else [ext_id]) \
        if payload.start == RecipeRun.BUILDS_ON else (payload.builds_on or [])
    run = _start(
        request, recipe, version=payload.version, agent_slug=source.agent_run.agent.slug,
        inputs={**(source.inputs or {}), **payload.inputs}, start=payload.start,
        builds_on=_runs_of(recipe, builds),
        request_as_sent=source.request_as_sent if payload.request_as_sent is None else payload.request_as_sent,
        request_as_sent_by=_email(request.user) if payload.request_as_sent is not None else source.request_as_sent_by,
        delete_after=payload.delete_after, dispatch=payload.dispatch, owned=_owned(payload), forked_from=source.agent_run,
        title=payload.title,
        request_source="" if payload.request_as_sent is not None else source.request_source,
    )
    return Status(201, _run_out(request, run))


@router.delete("/runs/{ext_id}/", response={204: None}, summary="Delete a recipe run")
@gate("content.write", "retention.manage", kind="content")  # its or the recipe's creator who may change it; an admin
def recipes_run_delete(request: HttpRequest, ext_id: str) -> Status:
    """The run, with its steps, artifacts and verdicts. What it links to outside
    canopy (a Drive doc, a sheet) is untouched. Its creator or the recipe's, while they
    may change the recipe, or a workspace admin."""
    run = access.run_or_404(request, ext_id)
    access.require_delete(request, run.recipe, run)
    services.delete_run(run)
    return Status(204, None)


@router.post("/runs/{ext_id}/share", response=RecipeRunShareOut, summary="Share a recipe run by link, or stop")
@gate("content.write", "project-member", "agent-edit", setting=True)  # `access.may_write_run`
def recipes_run_share(request: HttpRequest, ext_id: str, payload: RecipeRunShareIn) -> RecipeRunShareOut:
    """`rotate` mints a fresh share link (killing the old one); `revoke` stops sharing.
    A link opens this one run's page to anyone who has it: the request, steps, skills,
    artifacts, verdicts and diagnosis, never a session or the run's state."""
    run = access.run_or_404(request, ext_id)
    access.require_write(request, run.recipe)
    if payload.action == "revoke":
        run.share_token = None
        run.save(update_fields=["share_token", "updated_at"])
    else:
        run.rotate_share_token()
    return _share_out(run)


# ---- one recipe -------------------------------------------------------------


@router.get("/{slug}/", response=RecipeDetailOut, summary="Read a recipe with its versions")
@gate("member")  # narrowed by its access scope (`access.recipe_or_404`)
def recipes_get(request: HttpRequest, slug: str) -> RecipeDetailOut:
    """A recipe and every version of its prompt. A slug in two of your workspaces is a
    422: name the workspace (`/api/w/{ws}/recipes/…`)."""
    return _recipe_out(request, access.recipe_or_404(request, slug), detail=True)


@router.patch("/{slug}/", response={200: RecipeDetailOut, **refusals(422)}, summary="Change a recipe")
@gate("content.write", "project-member", "agent-edit", setting=True)  # it can change who may read it
def recipes_update(request: HttpRequest, slug: str, payload: RecipePatch) -> RecipeDetailOut:
    """Its title, purpose, where it stands (`standing`), skill, reference, metrics (each a
    name, or an object with `key` and optionally `label`, `format`, `hint`,
    `higher_is_better`), capture evidence and retention,
    or its access: moving it to another scope needs you may change it under both the
    old and the new. `default_retention_days: 0` clears it. The prompt is versioned:
    add a version instead."""
    recipe = access.recipe_or_404(request, slug)
    access.require_write(request, recipe)
    for field in ("title", "purpose", "standing", "skill", "reference", "metrics", "made_from"):
        value = getattr(payload, field)
        if value is not None:
            setattr(recipe, field, value)
    if payload.default_retention_days is not None:
        recipe.default_retention_days = payload.default_retention_days or None
    if payload.access_scope is not None or payload.project is not None or payload.agent is not None:
        _apply_scope(request, recipe, payload.access_scope, payload.project, payload.agent)
        access.require_write(request, recipe)
    recipe.save()
    return _recipe_out(request, recipe, detail=True)


@router.delete("/{slug}/", response={204: None}, summary="Delete a recipe")
@gate("content.write", "retention.manage", kind="content")  # its creator who may change it, or an admin
def recipes_delete(request: HttpRequest, slug: str) -> Status:
    """The recipe, its versions, and every run with its steps, artifacts and verdicts."""
    recipe = access.recipe_or_404(request, slug)
    access.require_delete(request, recipe)
    services.delete_recipe(recipe)
    return Status(204, None)


@router.post("/{slug}/versions", response={201: RecipeVersionOut}, summary="Add a version of a recipe's prompt")
@gate("content.write", "project-member", "agent-edit", kind="content")  # `access.may_write`
def recipes_version_add(request: HttpRequest, slug: str, payload: RecipeVersionIn) -> Status:
    """The next number (1, 2, …). Versions are append-only: say what changed and why
    in `changes`."""
    recipe = access.recipe_or_404(request, slug)
    access.require_write(request, recipe)
    try:
        version = services.add_version(recipe, by=request.user, **payload.model_dump())
    except services.RecipeError as exc:
        raise HttpError(409, str(exc)) from None
    return Status(201, _version_out(version))


@router.get("/{slug}/runs/", response=list[RecipeRunSummaryOut], summary="List a recipe's runs")
@gate("member")  # narrowed by the recipe's access scope
def recipes_runs_list(request: HttpRequest, slug: str, limit: int = 50) -> list[RecipeRunSummaryOut]:
    """Newest first."""
    recipe = access.recipe_or_404(request, slug)
    runs = (RecipeRun.objects.select_related("recipe", "version", "agent_run", "agent_run__agent",
                                             "agent_run__forked_from", "created_by")
            .prefetch_related("builds_on__agent_run").filter(recipe=recipe)
            .order_by("-created_at")[: max(1, min(limit, 500))])
    return [_run_summary(r) for r in runs]


@router.post("/{slug}/runs/", response={201: RecipeRunOut, **refusals(422)}, summary="Start a recipe run")
@gate("content.write", "project-member", "agent-edit", "agent.work", kind="content")  # + a turn's gates on dispatch
def recipes_run_create(request: HttpRequest, slug: str, payload: RecipeRunStartIn) -> Status:
    """A new run, `<slug>-YYYY-MM-DD-NNN`, on `agent` (default the recipe's). `fresh`
    carries nothing of earlier runs; `builds_on` names earlier runs of this recipe whose
    outputs and diagnoses are fed into its prompt. `request_as_sent` is the person's own
    message, verbatim, and `request_source` where and when it was sent; with no message
    both stay blank. `prompt` is the exact text the agent received; left out, it is
    composed from the version with `inputs` (and, on `dispatch`, replaced by what the
    queued turn is told). `title` names the run. `dispatch` also queues a turn for the
    agent, under the same gates as any agent turn; an agent asking for it says who owns the
    session that turn makes (`ownership`)."""
    recipe = access.recipe_or_404(request, slug)
    run = _start(
        request, recipe, version=payload.version, agent_slug=payload.agent, inputs=payload.inputs,
        start=payload.start, builds_on=_runs_of(recipe, payload.builds_on), request_as_sent=payload.request_as_sent,
        request_as_sent_by=payload.request_as_sent_by or _email(request.user), delete_after=payload.delete_after,
        dispatch=payload.dispatch, owned=_owned(payload), title=payload.title, request_source=payload.request_source, prompt=payload.prompt,
    )
    return Status(201, _run_out(request, run))
