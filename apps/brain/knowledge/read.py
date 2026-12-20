"""Answers over the graph for one reader: "what does canopy know about X that I may see", a search, and counts.

Store-neutral: everything goes through a `GraphStore` and a `Visibility`. A neighborhood is a breadth-first walk, one
store query per hop (`MAX_DEPTH`), capped (`MAX_FACTS`) with `notes` saying what was left out. Names are given at read:
a derived thing by its output's title (an output the reader may read), a project by its record only when they may read
it, a person as "you" or by their name."""
from __future__ import annotations

import datetime as dt

from django.contrib.auth import get_user_model

from apps.agents.models import AgentProject
from apps.agents.services.projects import project_read_q

from ..models import BrainOutput
from . import vocabulary as v
from .store import Entity, Fact, GraphStore, Ref, Visibility

MAX_DEPTH, MAX_FACTS = 3, 500


def neighborhood(store: GraphStore, vis: Visibility, root: Entity, *, depth: int = 1, as_of: dt.datetime | None = None,
                 known_at: dt.datetime | None = None, predicates=None) -> tuple[list[Fact], list[str]]:
    depth = max(1, min(depth, MAX_DEPTH))
    frontier, seen_entities, facts, notes = {root.id} | store.aliases(root.id), set(), {}, []
    for _ in range(depth):
        seen_entities |= frontier
        got = store.facts(vis, touching=frontier, predicates=predicates, as_of=as_of, known_at=known_at,
                          limit=MAX_FACTS - len(facts) + 1)
        nxt = set()
        for f in got:
            if len(facts) >= MAX_FACTS:
                notes.append(f"stopped at {MAX_FACTS} facts: ask about one of these things for more")
                return list(facts.values()), notes
            facts[f.id] = f
            nxt |= {f.subject, *([f.object] if f.object else [])}
        frontier = nxt - seen_entities
        if not frontier:
            break
    return list(facts.values()), notes


def names(entities: list[Entity], vis: Visibility, user) -> dict[int, str]:
    """entity id -> the name this reader is shown."""
    out = {e.id: e.name for e in entities}
    derived = {int(e.key.split(":", 1)[1]): e.id for e in entities
               if e.type in v.DERIVED and e.key.startswith("output:") and e.key.split(":", 1)[1].isdecimal()}
    if derived:
        for pk, title in BrainOutput.objects.filter(pk__in=list(derived)).filter(pk__in=vis.outputs).values_list(
                "pk", "title"):
            out[derived[pk]] = title
        for pk, eid in derived.items():
            out.setdefault(eid, "")
    projects = {int(e.key): e.id for e in entities if e.type == v.PROJECT and e.key.isdecimal()}
    if projects:
        readable = set(AgentProject.objects.filter(project_read_q(user), pk__in=list(projects))
                       .filter(pk__in=vis.projects).values_list("pk", flat=True))
        for pk, eid in projects.items():
            if pk not in readable:
                out[eid] = "a project you cannot read"
    people = {int(e.key): e.id for e in entities if e.type == v.PERSON and e.key.isdecimal()}
    if people:
        for u in get_user_model().objects.filter(pk__in=list(people)):
            out[people[u.pk]] = "you" if u.pk == getattr(user, "pk", None) else (u.get_full_name() or "a person")
    return out


def find(store: GraphStore, vis: Visibility, ref: str) -> Entity | None:
    """`type:key` (`agent:ada`, `repo:canopy-web`, `problem:output:41`, `project:7`) or an entity id, among the
    entities this reader reaches."""
    ref = (ref or "").strip()
    if ref.isdecimal():
        eid: int | None = int(ref)
    else:
        typ, _, key = ref.partition(":")
        if typ not in v.ENTITY_TYPES or not key:
            raise ValueError("name a thing as type:key (agent:ada, repo:canopy-web, project:7, problem:output:41) "
                             "or by its entity id")
        if typ == v.REPO:
            key = v.normal_repo(key)
        eid = store.resolve(Ref(typ, key))
    got = store.entities(vis, ids=[eid], limit=1) if eid is not None else []
    return got[0] if got else None


def search(store: GraphStore, vis: Visibility, q: str, *, types=None, limit: int = 50) -> list[Entity]:
    """Things whose key or record name matches `q`, and derived things whose output's title does (an output the reader
    may read)."""
    got = {e.id: e for e in store.entities(vis, q=q, types=types, limit=limit)}
    if q and (not types or set(types) & v.DERIVED):
        hits = (BrainOutput.objects.filter(pk__in=vis.outputs, kind__in=list(v.OUTPUT_TYPES), title__icontains=q)
                .values_list("pk", "kind")[:limit])
        ids = [i for i in (store.resolve(Ref(v.OUTPUT_TYPES[k], f"output:{pk}")) for pk, k in hits) if i]
        for e in store.entities(vis, ids=ids, types=types, limit=limit):
            got.setdefault(e.id, e)
    return list(got.values())[:limit]
