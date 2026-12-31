"""What canopy's records and Brain's outputs say, as graph facts (`store.Desired`), and keeping the store in step.

Each origin states its facts whole: a Brain output (`output:<pk>`), a project's record (`project:<pk>`) and a live
version of a person's HCP entry naming a project (`hcp:<entry_id>`). `sync`
compares what each says now with what is stored (`store.signatures`) and reconciles only the origins that differ, so a
pass over everything is a handful of queries when nothing changed. Nothing here copies a word: a derived thing (a
problem) is the output's own entity, named through the output at read (`read`); evidence carries the output's or the
project's rule for who reads it (`visibility`); a withdrawn or stale output's facts are no longer `active`.

Status history: a finding was `open` from when it was raised until its first decision (`brain.finding.decided`, its
time from `facts`), then has its status from `status_at`. A change seen live closes the old status at the new one's
start (`postgres.reconcile`), so later statuses keep their own time too.

Basis, in HCP's words: what a learner concluded is `inferred`; a status a person or agent decided, and a project's
record, are `attested`; what an agent says it took up is `declared`; an HCP entry keeps its own."""
from __future__ import annotations

import logging

from django.db import transaction
from django.utils import timezone

from apps.agents.models import Agent, AgentProject
from apps.contacts.models import PersonFact
from apps.events import activity
from apps.events.models import Activity
from apps.products.models import ProductArea

from ..models import BrainOutput, KnowledgeAssertion, KnowledgeEvidence, LearningGroup
from . import vocabulary as v
from .postgres import PostgresGraphStore
from .store import Desired, Evidence, GraphStore, Ref, signature_of

logger = logging.getLogger(__name__)

#: The one store in use. A graph database would be another `GraphStore` set here.
STORE: GraphStore = PostgresGraphStore()

_VERIFIED = {"accepted": KnowledgeAssertion.CONFIRMED, "done": KnowledgeAssertion.CONFIRMED,
             "dismissed": KnowledgeAssertion.REFUTED}
_STATE = {BrainOutput.ACTIVE: KnowledgeAssertion.ACTIVE, BrainOutput.STALE: KnowledgeAssertion.STALE,
          BrainOutput.WITHDRAWN: KnowledgeAssertion.WITHDRAWN}


def output_ref(out_id: int, kind: str) -> Ref:
    return Ref(v.OUTPUT_TYPES[kind], f"output:{out_id}")


def _root(out: BrainOutput, by_id: dict) -> int:
    seen, cur = set(), out
    while cur.merged_into_id and cur.pk not in seen:
        seen.add(cur.pk)
        nxt = by_id.get(cur.merged_into_id)
        if nxt is None:
            return cur.merged_into_id
        cur = nxt
    return cur.pk


def _confidence(out: BrainOutput) -> float | None:
    c = (out.judgment or {}).get("confidence")
    return float(c) if isinstance(c, (int, float)) and 0 <= c <= 1 else None


def _verification(out: BrainOutput) -> str:
    """A person's decision: accepted or done confirms, dismissed refutes. A random audit's label (`audits`) is an
    agent's: it measures learning and confirms nothing."""
    return _VERIFIED.get(out.status, KnowledgeAssertion.UNVERIFIED)


def stated(out: BrainOutput, agents: dict, names: dict) -> list[tuple[str, Ref]]:
    """The learner's own `body.facts` (checked at emit, `check_stated`): (predicate, object) for what the output
    touches. One that no longer resolves (an agent removed) is left out, and so is a specialty's skill: its name is for
    those who read the specialty, which the graph does not ask (`concerns.shown` does)."""
    rows = (out.body or {}).get("facts") if isinstance(out.body, dict) else None
    got = []
    for row in rows if isinstance(rows, list) else []:
        try:
            typ, key = v.parse(str((row or {}).get("object") or ""))
        except ValueError:
            continue
        pred = (row or {}).get("predicate")
        if pred not in v.LEARNER_STATED or typ in (v.PERSON, v.SKILL) or (typ == v.AGENT and key not in agents):
            continue
        plain = key if typ in (v.AGENT, v.REPO, v.AREA) else ""
        got.append((pred, Ref(typ, key, name=names.get((typ, key), plain))))
    return got


def _fixed_in(out: BrainOutput, agents: dict, names: dict) -> Ref | None:
    """Where its fix belongs (`BrainOutput.fix_in`), as the graph names it; None for a skill, or an agent since removed."""
    if not out.fix_in:
        return None
    typ, key = v.parse(out.fix_in)
    if typ == v.SKILL or (typ == v.AGENT and key not in agents):
        return None
    return Ref(typ, key, name=names.get((typ, key), "" if typ == v.PROJECT else key))


def output_facts(out: BrainOutput, *, first_decided=None, agents: dict | None = None, names: dict | None = None,
                 roots: dict | None = None) -> list[Desired]:
    """The facts output `out` states now. `first_decided` is when it first left `open`; `agents` slug -> exists;
    `names` (type, key) -> name for records; `roots` output pk -> the output it was merged into; all prefetched by `sync`."""
    if out.kind not in v.OUTPUT_TYPES or out.merged_into_id:
        return []
    agents, names, roots = agents or {}, names or {}, roots or {}
    me = output_ref(out.pk, out.kind)
    ev = (Evidence(KnowledgeEvidence.OUTPUT, out.pk),)
    common = {"evidence": ev, "confidence": _confidence(out), "verification": _verification(out),
              "state": _STATE.get(out.state, KnowledgeAssertion.WITHDRAWN)}
    t0 = out.created_at
    facts = [Desired(me, "observed_in", object=Ref(v.WORKSPACE, out.workspace_id, name=out.workspace_id),
                     valid_from=t0, **common)]
    if out.status != "open" and first_decided is not None and first_decided > t0:
        facts.append(Desired(me, "status", value={"status": "open"}, valid_from=t0, valid_to=first_decided, **common))
        facts.append(Desired(me, "status", value={"status": out.status}, valid_from=out.status_at or first_decided,
                             basis=KnowledgeAssertion.ATTESTED, **common))
    else:
        facts.append(Desired(me, "status", value={"status": out.status},
                             valid_from=(out.status_at if out.status != "open" and out.status_at else t0),
                             basis=(KnowledgeAssertion.INFERRED if out.status == "open"
                                    else KnowledgeAssertion.ATTESTED), **common))
    body = out.body if isinstance(out.body, dict) else {}
    if isinstance(body.get("type"), str) and body["type"].strip():
        facts.append(Desired(me, "issue_type", value={"type": body["type"].strip()[:40]}, valid_from=t0, **common))
    about = None
    if out.subject_type == "person" and out.subject:
        about = Ref(v.PERSON, out.subject)
    elif out.subject_type == "project" and out.subject:
        about = Ref(v.PROJECT, out.subject, name=names.get((v.PROJECT, out.subject), ""))
    elif out.subject_type == "group" and out.subject:
        about = Ref(v.GROUP, out.subject, name=names.get((v.GROUP, out.subject), ""))
    elif out.subject_type == "agent" and out.subject:
        slug = names.get((v.AGENT, out.subject), "")
        if slug:
            about = Ref(v.AGENT, slug, name=slug)
    if about is not None:
        facts.append(Desired(me, "about", object=about, valid_from=t0, **common))
    belongs = body.get("fix_belongs") if isinstance(body.get("fix_belongs"), dict) else {}
    slugs = {str(belongs.get("agent") or "").strip().lower()}
    if about is not None and about.type == v.AGENT:
        slugs.add(about.key)
    for slug in sorted(s for s in slugs if s and s in agents):
        facts.append(Desired(me, "affects", object=Ref(v.AGENT, slug, name=slug), valid_from=t0, **common))
    if repo := v.normal_repo(str(belongs.get("repo") or "")):
        facts.append(Desired(me, "belongs_to", object=Ref(v.REPO, repo, name=repo), valid_from=t0, **common))
    if (home := _fixed_in(out, agents, names)) is not None and all(d.object != home or d.predicate != "belongs_to"
                                                                   for d in facts):
        facts.append(Desired(me, "belongs_to", object=home, valid_from=t0, **(common if out.fix_in_by_id is None else {
            **common, "basis": KnowledgeAssertion.ATTESTED})))
    have = {(d.predicate, d.object) for d in facts if d.object is not None}
    for pred, obj in stated(out, agents, names):
        if (pred, obj) not in have and v.PREDICATES[pred][1] and obj.type in v.PREDICATES[pred][1]:
            facts.append(Desired(me, pred, object=obj, valid_from=t0, **common))
            have.add((pred, obj))
    if out.recurs_of_id and out.kind == "finding":
        root = roots.get(out.recurs_of_id, out.recurs_of_id)
        facts.append(Desired(me, "recurs_of", object=Ref(v.PROBLEM, f"output:{root}"), valid_from=t0, **common))
    if out.status == "done":
        for ref in out.fix_refs or []:
            url = str((ref or {}).get("url") or "")[:500]
            if url and (ref or {}).get("kind") != "test":            # a test proves the fix; it is not the change
                facts.append(Desired(me, "fixed_by", object=Ref(v.CHANGE, url, name=url),
                                     valid_from=out.status_at or t0, basis=KnowledgeAssertion.ATTESTED, **common))
    return facts


def project_facts(p: AgentProject) -> list[Desired]:
    """A project's record: the workspace it is part of and who works on it (its member agents and people)."""
    me = Ref(v.PROJECT, str(p.pk), name=p.name)
    ev = (Evidence(KnowledgeEvidence.PROJECT, p.pk),)
    rec = {"evidence": ev, "basis": KnowledgeAssertion.ATTESTED}
    facts = [Desired(me, "part_of", object=Ref(v.WORKSPACE, p.workspace_id, name=p.workspace_id),
                     valid_from=p.created_at, **rec)]
    for a in p.member_agents.all():
        facts.append(Desired(Ref(v.AGENT, a.slug, name=a.slug), "works_on", object=me, valid_from=p.created_at, **rec))
    for m in p.people.all():
        facts.append(Desired(Ref(v.PERSON, str(m.user_id)), "works_on", object=me, valid_from=m.added_at, **rec))
    return facts


def _live_hcp():
    """HCP entries the graph may join: the live, served version of a `project` entry that names a workspace project,
    of a person who is a canopy user (the graph names a person by their user)."""
    return (PersonFact.objects.filter(kind="project", project__isnull=False, superseded_at__isnull=True,
                                      retracted_at__isnull=True, status=PersonFact.ACTIVE, person__user__isnull=False)
            .exclude(project__visibility=AgentProject.PERSONAL).select_related("person", "project"))


def hcp_facts(e: PersonFact) -> list[Desired]:
    """`person works_on project` from the person's own HCP entry, with the entry's basis. Shown only to that person,
    while the entry is live (`postgres._seen`); its words are never copied."""
    basis = e.basis if e.basis in KnowledgeAssertion.BASES else KnowledgeAssertion.DECLARED
    return [Desired(Ref(v.PERSON, str(e.person.user_id)), "works_on",
                    object=Ref(v.PROJECT, str(e.project_id), name=e.project.name), valid_from=e.created_at,
                    evidence=(Evidence(KnowledgeEvidence.HCP_ENTRY, e.pk),), basis=basis)]


def _stated_raw(out: BrainOutput):
    rows = (out.body or {}).get("facts") if isinstance(out.body, dict) else None
    for row in rows if isinstance(rows, list) else []:
        try:
            yield (row or {}).get("predicate"), v.parse(str((row or {}).get("object") or ""))
        except ValueError:
            continue
    if out.fix_in:
        yield "belongs_to", v.parse(out.fix_in)


def _area_exists(key: str) -> bool:
    product, _, area = key.partition("/")
    return bool(product and area) and ProductArea.objects.filter(product__slug=product, key=area).exclude(
        status=ProductArea.RETIRED).exists()


def check_stated(body: dict, *, workspaces: set[str], sources=()) -> None:
    """What a learner states about its output (`body.facts`), checked at emit: at most `MAX_STATED`, each
    `{predicate, object}` with a predicate of `LEARNER_STATED`, an object of the type it takes, never a person; an
    agent that exists; a project of the run's workspaces; a skill a session of `sources`, the ones the output cites, did
    load. ValueError, saying which, otherwise."""
    memo: dict = {}
    rows = body.get("facts")
    if not isinstance(rows, list) or len(rows) > v.MAX_STATED:
        raise ValueError(f"facts is a list of at most {v.MAX_STATED} {{predicate, object}}")
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) - {"predicate", "object"}:
            raise ValueError(f"facts[{i}] is {{predicate, object}} and nothing else")
        pred = row.get("predicate")
        if pred not in v.LEARNER_STATED:
            raise ValueError(f"facts[{i}].predicate is one of {', '.join(sorted(v.LEARNER_STATED))}")
        typ, key = v.parse(str(row.get("object") or ""))
        # where the fix belongs has a field of its own (`BrainOutput.fix_in`); here it is a repository only
        allowed = frozenset({v.REPO}) if pred == "belongs_to" else v.PREDICATES[pred][1] or frozenset()
        if typ == v.PERSON or typ not in allowed:
            raise ValueError(f"facts[{i}]: {pred} takes an object of {sorted(allowed - {v.PERSON})}, not {typ}")
        check_thing(typ, key, workspaces=workspaces, sources=sources, where=f"facts[{i}]", memo=memo)


def check_thing(typ: str, key: str, *, workspaces: set[str], sources=(), where: str, memo: dict | None = None) -> None:
    """That `typ:key` is something a run may name: it exists, in the run's workspaces, and a skill was loaded by a
    session of `sources`. ValueError, starting with `where`, otherwise."""
    from .. import concerns  # noqa: PLC0415 — cycle: concerns -> knowledge

    memo = {} if memo is None else memo
    if typ == v.AGENT and not Agent.objects.filter(slug=key).exists():
        raise ValueError(f"{where}: no agent {key!r}")
    if typ == v.PROJECT and not (key.isdecimal() and AgentProject.objects.filter(
            pk=int(key), workspace_id__in=sorted(workspaces)).exclude(visibility=AgentProject.PERSONAL).exists()):
        raise ValueError(f"{where}: project {key!r} is not a workspace project of this run's workspaces "
                         "(name it by its id)")
    if typ == v.AREA and not _area_exists(key):
        raise ValueError(f"{where}: no product area {key!r} (name it <product>/<area key>, one that is not "
                         "retired)")
    if typ == v.SKILL:
        if "used" not in memo:
            memo["used"] = concerns.skills_of_sources(sources)
        if key not in memo["used"]:
            raise ValueError(f"{where}: no session this cites loaded the skill {key!r} (name one from a cited "
                             "session's `may_name`)")
    if typ == v.GROUP and not (key.isdecimal() and LearningGroup.objects.filter(
            pk=int(key), workspace_id__in=sorted(workspaces)).exists()):
        raise ValueError(f"{where}: learning group {key!r} is not one of this run's workspaces")


def _first_decisions(ids) -> dict[int, object]:
    out: dict[int, object] = {}
    rows = Activity.objects.filter(kind=activity.BRAIN_FINDING_DECIDED, ref__startswith="brain-output:")
    if ids is not None:
        rows = rows.filter(ref__regex=r"^brain-output:(" + "|".join(str(i) for i in ids) + "):") if ids else rows.none()
    for ref, at in rows.values_list("ref", "at"):
        try:
            pk = int(ref.split(":")[1])
        except (IndexError, ValueError):
            continue
        if pk not in out or at < out[pk]:
            out[pk] = at
    return out


def _origins(output_ids=None, project_ids=None, hcp_ids=None) -> dict[str, tuple[str, list[Desired]]]:
    """origin -> (workspace, the facts it states now)."""
    outs = BrainOutput.objects.select_related("capability")
    if output_ids is not None:
        outs = outs.filter(pk__in=sorted(set(output_ids)))
    outs = list(outs)
    by_id = {o.pk: o for o in outs}
    if output_ids is not None:   # a merged chain may run outside the ones named
        for o in BrainOutput.objects.filter(pk__in={o.merged_into_id for o in outs if o.merged_into_id}):
            by_id.setdefault(o.pk, o)
    roots = {pk: _root(o, by_id) for pk, o in by_id.items()}
    decided = _first_decisions(None if output_ids is None else [o.pk for o in outs])
    agent_rows = list(Agent.objects.values_list("pk", "slug"))
    agents = {slug: True for _, slug in agent_rows}
    names = {(v.AGENT, str(pk)): slug for pk, slug in agent_rows}
    names.update({(v.PROJECT, str(pk)): n for pk, n in AgentProject.objects.filter(
        pk__in=[int(o.subject) for o in outs if o.subject_type == "project" and o.subject.isdecimal()])
        .values_list("pk", "name")})
    stated_projects = {key for o in outs for pred, (typ, key) in _stated_raw(o) if typ == v.PROJECT}
    names.update({(v.PROJECT, str(pk)): n for pk, n in AgentProject.objects.filter(
        pk__in=[int(k) for k in stated_projects if k.isdecimal()]).values_list("pk", "name")})
    names.update({(v.GROUP, str(pk)): n for pk, n in LearningGroup.objects.filter(
        pk__in=[int(o.subject) for o in outs if o.subject_type == "group" and o.subject.isdecimal()])
        .values_list("pk", "name")})
    origins = {f"output:{o.pk}": (o.workspace_id, output_facts(o, first_decided=decided.get(o.pk), agents=agents,
                                                                names=names, roots=roots))
               for o in outs}
    projects = AgentProject.objects.prefetch_related("member_agents", "people")
    if project_ids is not None:
        projects = projects.filter(pk__in=sorted(set(project_ids)))
    whole = output_ids is None and project_ids is None and hcp_ids is None
    if project_ids is not None or whole:
        origins.update({f"project:{p.pk}": (p.workspace_id, project_facts(p)) for p in projects})
    if hcp_ids is not None or whole:
        entries = _live_hcp() if hcp_ids is None else _live_hcp().filter(entry_id__in=sorted(set(hcp_ids)))
        origins.update({f"hcp:{e.entry_id}": (e.project.workspace_id, hcp_facts(e)) for e in entries})
        for eid in set(hcp_ids or ()) - {e.entry_id for e in entries}:
            origins[f"hcp:{eid}"] = ("", [])          # no live version now: it states nothing
    return origins


def _merges(output_ids=None) -> None:
    dups = BrainOutput.objects.filter(merged_into__isnull=False, kind__in=list(v.OUTPUT_TYPES))
    if output_ids is not None:
        dups = dups.filter(pk__in=sorted(set(output_ids)))
    pairs = {(output_ref(pk, kind), output_ref(into, into_kind)) for pk, kind, into, into_kind in dups.values_list(
        "pk", "kind", "merged_into_id", "merged_into__kind") if into_kind in v.OUTPUT_TYPES}
    if pairs:
        for alias, into in sorted(pairs - STORE.merges(set(v.OUTPUT_TYPES.values())), key=lambda p: p[0].key):
            STORE.merge(alias, into)


def unmerged(out: BrainOutput) -> None:
    """`out` was taken out of the finding it was merged into: it is a thing of its own in the graph again."""
    if out.kind in v.OUTPUT_TYPES:
        STORE.unmerge(output_ref(out.pk, out.kind), origin=f"output:{out.pk}")


def sync(*, output_ids=None, project_ids=None, hcp_ids=None, store: GraphStore | None = None) -> dict:
    """Bring the graph in step with what its origins say now: all of them, or the outputs, projects and HCP entries
    named. Only an origin whose facts differ from what is stored is written. Returns counts."""
    store = store or STORE
    now = timezone.now()
    whole = output_ids is None and project_ids is None and hcp_ids is None
    origins = _origins(output_ids, project_ids, hcp_ids)
    stored = store.signatures(None if whole else origins.keys())
    done = {"origins": len(origins), "written": 0, "added": 0, "closed": 0, "superseded": 0, "kept": 0}
    for origin in set(stored) - set(origins):       # an origin that is gone states nothing now
        if whole and origin.startswith(("output:", "project:", "hcp:")):
            origins[origin] = ("", [])
    for origin, (workspace, desired) in origins.items():
        namespace = v.CANOPY
        want = {signature_of(namespace, workspace, d, d.predicate in v.FUNCTIONAL) for d in desired}
        if want == stored.get(origin, set()):
            continue
        try:
            counts = store.reconcile(workspace, namespace, origin, desired, now=now)
        except Exception:  # noqa: BLE001 — one origin must not stop the pass; the next one tries again
            logger.exception("could not bring knowledge origin %s in step", origin)
            continue
        done["written"] += 1
        for k in ("added", "closed", "superseded", "kept"):
            done[k] += counts.get(k, 0)
    if output_ids is None and whole or output_ids:
        _merges(output_ids)
    return done


def learned(agent: Agent, out: BrainOutput, *, taken: bool = True,
            store: GraphStore | None = None) -> tuple[BrainOutput, bool]:
    """`agent learned out` (the output it was merged into, if any), in the agent's own namespace, resting on the output;
    `taken=False` takes it back. Returns (the output it is about, whether anything changed). The caller checked the agent
    may read the output."""
    store = store or STORE
    root = out
    while root.merged_into_id:
        root = BrainOutput.objects.get(pk=root.merged_into_id)
    # What it learned before a merge rests on the output merged away: look for it under every one folded into the root.
    ids, folded = [root.pk], [root.pk]
    while folded:
        folded = list(BrainOutput.objects.filter(merged_into_id__in=folded).exclude(pk__in=ids)
                      .values_list("pk", flat=True))
        ids += folded
    origins = [f"learned:{agent.slug}:{pk}" for pk in ids]
    signed = store.signatures(origins)
    have = [o for o in origins if signed.get(o)]
    if bool(have) == taken:
        return root, False
    now = timezone.now()
    desired = [Desired(Ref(v.AGENT, agent.slug, name=agent.slug), "learned", object=output_ref(root.pk, root.kind),
                       valid_from=now, evidence=(Evidence(KnowledgeEvidence.OUTPUT, root.pk),),
                       basis=KnowledgeAssertion.DECLARED)] if taken else []
    for origin in have or origins[:1]:
        store.reconcile(root.workspace_id, v.agent_namespace(agent.slug), origin, desired, now=now)
    return root, True


def after_commit(*, output_ids=None, project_ids=None) -> None:
    """Sync the named outputs or projects when the act that changed them commits. Never fails the act."""
    def run():
        try:
            sync(output_ids=output_ids, project_ids=project_ids)
        except Exception:  # noqa: BLE001 — the tick catches up
            logger.exception("knowledge sync after commit failed")

    transaction.on_commit(run)
