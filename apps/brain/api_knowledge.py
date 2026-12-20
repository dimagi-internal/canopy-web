"""`/api/w/<ws>/brain/knowledge/...`: what canopy knows, as typed facts with provenance, for the reader asking.

A member's read (`@gate("member")`): every fact is shown by the rule of the evidence it rests on
(`knowledge.visibility`): a Brain output by `outputs.visible_to` (the manager and owners' legs only to the person as
themselves or an admin agent in its own turn), a project's record by whoever may read the project; only in this workspace and the ones below it the
reader is in. A learning run's own turn may not read it: a learner learns from the sessions it is given, never from
what other runs concluded. Read only; MCP tools like the other brain reads."""
from __future__ import annotations

import datetime as dt

from django.http import HttpRequest
from apps.agents.models import Agent
from ninja import Router

from apps.api.auth import session_auth
from apps.api.errors import TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.workspaces import services as wsvc

from . import actor as actor_mod
from . import outputs, person
from .knowledge import project as kproject
from .knowledge import read as kread
from .knowledge import visibility
from .knowledge import vocabulary as v
from .knowledge.store import Entity, Fact
from .models import BrainOutput
from .schemas import KnowledgeAboutOut, KnowledgeCountsOut, KnowledgeLearnedIn, KnowledgeLearnedOut, KnowledgeSearchOut

router = Router(auth=session_auth, tags=["brain"])


def _vis(request: HttpRequest):
    pin = getattr(request, "workspace_slug", None) or ""
    if not pin:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail="name the workspace: call it under /api/w/<workspace>/")
    actor, why = actor_mod.resolve(request)
    if why == "brain_run":
        raise ProblemError(403, "A learning run may not read the knowledge graph", type_=TYPE_FORBIDDEN,
                           detail="a learner learns from the sessions its run is given, not from what other runs "
                                  "concluded")
    acting = actor if actor is not None and actor.is_agent else None
    return visibility.of(request.user, {pin} | wsvc.descendant_slugs({pin}),
                         as_person=acting is None and person.is_person(request), acting=acting)


def _entities(entities: list[Entity], vis, user) -> list[dict]:
    shown = kread.names(entities, vis, user)
    return [{"id": e.id, "type": e.type, "key": e.key, "namespace": e.namespace, "name": shown.get(e.id, e.name)}
            for e in entities]


def _fact(f: Fact) -> dict:
    return {"id": f.id, "workspace": f.workspace, "namespace": f.namespace, "subject": f.subject,
            "predicate": f.predicate, "object": f.object, "value": f.value, "confidence": f.confidence,
            "verification": f.verification, "valid_from": f.valid_from, "valid_to": f.valid_to,
            "recorded_at": f.recorded_at, "superseded_at": f.superseded_at,
            "evidence": [{"kind": e.kind, "ref": str(e.ref)} for e in f.evidence]}


@router.get("/brain/knowledge/about", response={200: KnowledgeAboutOut, **refusals(403, 404, 422)},
            summary="What canopy knows about one thing that you may see, with where each fact came from")
@gate("member")  # each fact by the rule of its evidence (apps/brain/knowledge/visibility.py)
def knowledge_about(request: HttpRequest, entity: str, depth: int = 1, as_of: dt.datetime | None = None,
                    known_at: dt.datetime | None = None, predicate: str = "") -> dict:
    """The facts about `entity` (`type:key`: `agent:ada`, `repo:canopy-web`, `project:7`, `problem:output:41`,
    `workspace:dimagi`, `person:12`; or an entity id) and, with `depth` 2 or 3, about the things those facts reach.
    Each fact is typed (`predicate`: observed_in, about, affects, belongs_to, recurs_of, fixed_by, status, issue_type,
    works_on, part_of), bitemporal (`valid_from`/`valid_to` in the world, `recorded_at`/`superseded_at` in canopy) and
    names its evidence (a Brain output or a project's record). `as_of` answers what was true then, as canopy believes
    now; `known_at` what canopy itself believed then (with `as_of`, both). `predicate`
    narrows to one (comma-separated for several). Only what you may see; capped, `notes` says what was left out."""
    vis = _vis(request)
    try:
        root = kread.find(kproject.STORE, vis, entity)
    except ValueError as e:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION, detail=str(e)) from e
    if root is None:
        raise ProblemError(404, "Canopy knows nothing about that which you may see", type_=TYPE_NOT_FOUND)
    preds = {p.strip() for p in predicate.split(",") if p.strip()} or None
    if preds and preds - set(v.PREDICATES):
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail=f"predicate is one of {', '.join(sorted(v.PREDICATES))}")
    facts, notes = kread.neighborhood(kproject.STORE, vis, root, depth=depth, as_of=as_of, known_at=known_at,
                                      predicates=preds)
    ids = {root.id} | {f.subject for f in facts} | {f.object for f in facts if f.object}
    others = [e for e in kproject.STORE.entities(vis, ids=ids, limit=len(ids) + 1) if e.id != root.id]
    shown = _entities([root, *others], vis, request.user)
    return {"entity": shown[0], "entities": shown[1:], "facts": [_fact(f) for f in facts], "as_of": as_of,
            "known_at": known_at, "notes": notes}


@router.get("/brain/knowledge/search", response={200: KnowledgeSearchOut, **refusals(403, 422)},
            summary="Find things canopy knows about, by name or key, that you may see")
@gate("member")  # each thing only when a fact you may see reaches it
def knowledge_search(request: HttpRequest, q: str = "", type: str = "", limit: int = 50) -> dict:  # noqa: A002
    """Things (people, agents, projects, repos, workspaces, problems, practices, patterns, risks, changes) whose key or
    name matches `q`, or a problem whose finding's title does; `type` narrows to one or more (comma-separated). Ask
    `knowledge_about` with one's `type:key` for what canopy knows about it."""
    types = {t.strip() for t in type.split(",") if t.strip()} or None
    if types and types - v.ENTITY_TYPES:
        raise ProblemError(422, "Invalid request", type_=TYPE_VALIDATION,
                           detail=f"type is one of {', '.join(sorted(v.ENTITY_TYPES))}")
    vis = _vis(request)
    found = kread.search(kproject.STORE, vis, q.strip()[:200], types=types, limit=max(1, min(limit, 200)))
    return {"entities": _entities(found, vis, request.user)}


@router.get("/brain/knowledge/counts", response={200: KnowledgeCountsOut, **refusals(403, 422)},
            summary="How much canopy knows here that you may see, by kind of fact")
@gate("member")  # counts over the facts you may see
def knowledge_counts(request: HttpRequest) -> dict:
    """Current facts you may see here and below, by predicate and by the type of thing they are about."""
    return kproject.STORE.counts(_vis(request))


def _the_agent(request: HttpRequest):
    actor, why = actor_mod.resolve(request)
    if actor is None or not actor.is_agent:
        detail = ("a learning run's own turn records nothing it took up" if why == "brain_run"
                  else "an agent records what it took up from its own login, in its own turn a person answers for")
        raise ProblemError(403, "Only an agent in its own turn may do this", type_=TYPE_FORBIDDEN, detail=detail)
    return actor


@router.post("/brain/knowledge/learned", response={200: KnowledgeLearnedOut, **refusals(403, 404, 422)},
             summary="Record that your agent took up a finding or practice (in its own namespace)")
@gate("agent-login", kind="content")  # an agent's own login in its own turn; the output by outputs.visible_to
def knowledge_learned(request: HttpRequest, payload: KnowledgeLearnedIn) -> dict:
    """Say this agent now acts on Brain output `output` (a finding it guards against, a practice it follows, a pattern or
    risk it watches), as `agent:<slug> learned <it>` in the agent's own namespace: read by the agent and its owner, and
    only while they may read the output. Which lessons reached which agents, and whether the problem came back, is then a
    query. `taken: false` takes it back. Words stay the output's: nothing is copied."""
    actor = _the_agent(request)
    agent: Agent = actor.agent
    out = BrainOutput.objects.filter(pk=payload.output, kind__in=list(v.OUTPUT_TYPES)).first()
    if out is None or not outputs.visible_to(actor.user, acting=actor).filter(pk=out.pk).exists():
        raise ProblemError(404, "No such finding, practice, pattern or risk that your agent may read",
                           type_=TYPE_NOT_FOUND)
    root, changed = kproject.learned(agent, out, taken=payload.taken)
    return {"agent": agent.slug, "output": root.pk, "taken": payload.taken, "changed": changed}
