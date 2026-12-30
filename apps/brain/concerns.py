"""What a finding concerns besides its own subject: projects, agents, repos, product areas and the skills of a specialty.

One finding, shown wherever it belongs, instead of one per thing it touches. A run says it in `body.facts`
(`knowledge.vocabulary.LEARNER_STATED`), and a project's or specialty's page lists the findings that name it
(`naming`). Naming something never opens a finding: who reads it is still
`outputs.visible_to` alone, and a reader is told the name only of a project they read (`shown`).

**The skills a session used** (`skills_used`) come from the projects connection's call log, which records each skill of
a specialty that is loaded and the turn it was loaded in (`apps/agents/specialty_upkeep.py`). A run is given them with
the session (`named_in`), and may name only a skill that a session it cites did load (`knowledge.project.check_stated`):
a specialty hears about its method from sessions that used it. A session with no turn on canopy (a terminal's) has none."""
from __future__ import annotations

from collections import defaultdict

from django.apps import apps as django_apps
from django.db.models import Q

from apps.agents.models import AgentProject
from apps.agents.services.projects import project_read_q
from apps.agents.specialty_upkeep import LOADED
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.workspaces import services as wsvc

from .knowledge import vocabulary as v
from .models import BrainSource, SourceLink


def skills_used(session_ids) -> dict:
    """session id -> the skills its turns loaded, as `(specialty, skill name)`, each once, by address and name.
    None of a specialty that is personal, of another organisation or keeps its learning to its people: its skills are
    not named outside it."""
    ids = list(session_ids)
    turns = {str(t): home or chat for t, home, chat in    # as `Turn.home_session`: an email turn's chat is only its anchor
             Turn.objects.filter(Q(canopy_session_id__in=ids) | Q(chat_session_id__in=ids, canopy_session__isnull=True))
             .values_list("pk", "canopy_session_id", "chat_session_id")}
    if not turns:
        return {}
    log = django_apps.get_model("mcp", "MCPAuditLog")          # by label: the call log is `mcp`'s, a layer above
    loads = defaultdict(set)
    for turn, summary in (log.objects.filter(tool=LOADED, ok=True, turn_id__in=list(turns)).order_by()
                          .values_list("turn_id", "args_summary").distinct()):
        address, _, skill = summary.partition(" ")
        if skill.strip():
            loads[address, skill.strip()].add(turns[turn])
    where = Q(pk__in=[])
    for address, _ in loads:
        ws, _, handle = address.partition("/")
        where |= Q(workspace_id=ws, handle=handle)
    specialties = {p.address: p for p in AgentProject.objects.filter(
        where, kind=AgentProject.SPECIALTY, learning_people_only=False).exclude(visibility=AgentProject.PERSONAL)}
    at = dict(Session.objects.filter(pk__in=set(turns.values())).values_list("pk", "workspace_id"))
    root = wsvc.tree_roots({*at.values(), *(p.workspace_id for p in specialties.values())})
    out = defaultdict(list)
    for (address, skill), sessions in sorted(loads.items()):
        if (p := specialties.get(address)) is not None:
            for s in sessions:
                if root[at[s]] == root[p.workspace_id]:
                    out[s].append((p, skill))
    return dict(out)


def skill_key(project_pk, skill: str) -> str:
    return f"{project_pk}/{skill}"


def skills_of_sources(source_ids) -> set[str]:
    """The graph keys (`skill_key`) of every skill the sessions of these sources loaded."""
    sessions = BrainSource.objects.filter(pk__in=list(source_ids), session__isnull=False).values_list("session_id", flat=True)
    return {skill_key(p.pk, skill) for used in skills_used(sessions).values() for p, skill in used}


def named_in(sources) -> dict[int, list[dict]]:
    """source id -> what a finding from its session may name besides the run's subject, `{object, name}`: the workspace
    projects it is firmly tied to and the skills it loaded. `object` goes in `body.facts` as it is. A project that
    keeps its learning to its people is not named to a run about something else."""
    sources = list(sources)
    ties = defaultdict(list)
    for src, subject in (SourceLink.objects.filter(source__in=[s.pk for s in sources], tier=SourceLink.CORE,
                                                   subject_type=SourceLink.PROJECT_SUBJECT)
                         .values_list("source_id", "subject")):
        ties[src].append(subject)
    projects = {str(p.pk): p for p in AgentProject.objects.filter(
        pk__in={s for subjects in ties.values() for s in subjects}, learning_people_only=False)
        .exclude(visibility=AgentProject.PERSONAL)}
    used = skills_used({s.session_id for s in sources if s.session_id})
    out = {}
    for s in sources:
        rows = [{"object": f"{v.PROJECT}:{k}", "name": projects[k].name} for k in sorted(ties[s.pk]) if k in projects]
        rows += [{"object": f"{v.SKILL}:{skill_key(p.pk, skill)}", "name": f"{p.name}: {skill}"}
                 for p, skill in used.get(s.session_id, [])]
        if rows:
            out[s.pk] = rows
    return out


def naming(project: AgentProject) -> Q:
    """The outputs that name `project`, or a skill of it, as what they are about. Read from what each says itself and
    not from the graph, which holds no task or idea (`vocabulary.OUTPUT_TYPES`)."""
    return (Q(body__facts__icontains=f'"{v.PROJECT}:{project.pk}"')
            | Q(body__facts__icontains=f'"{v.SKILL}:{skill_key(project.pk, "")}'))


def facts_of(body) -> list[dict]:
    rows = body.get("facts") if isinstance(body, dict) else None
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def together(*bodies, also=()) -> list[dict]:
    """What several bodies say they concern, each once, the first ones first, at most as many as a body may hold."""
    out = []
    for row in [r for b in bodies for r in facts_of(b)] + list(also):
        if row not in out:
            out.append(row)
    return out[:v.MAX_STATED]


def without_facts(body):
    """A body as a reader is given it: what it names is told by `shown`, which leaves out what they may not read."""
    return {k: x for k, x in body.items() if k != "facts"} if isinstance(body, dict) else body


def _named(out) -> list[tuple[str, str]]:
    got = []
    for row in facts_of(out.body):
        try:
            thing = v.parse(str(row.get("object") or ""))
        except ValueError:
            continue
        if thing not in got and thing != (out.subject_type, out.subject):
            got.append(thing)
    return got


def shown(user, rows) -> dict[int, list[dict]]:
    """output id -> what it concerns besides its subject, `{type, object, name, url}`, for rows `user` already reads. A project,
    or a specialty's skill, is left out unless they read the project, and so is a learning group."""
    named = {o.pk: _named(o) for o in rows}
    wanted = {int(pk) for things in named.values() for typ, key in things if typ in (v.PROJECT, v.SKILL)
              for pk in [key.partition("/")[0]] if pk.isdecimal()}
    mine = {str(p.pk): p for p in AgentProject.objects.filter(
        project_read_q(user), pk__in=wanted, workspace_id__in=wsvc.user_workspace_slugs(user))} if wanted else {}
    out = {}
    for pk, things in named.items():
        got = []
        for typ, key in things:
            if typ in (v.AGENT, v.REPO, v.AREA):
                got.append({"type": typ, "object": f"{typ}:{key}", "name": key, "url": ""})
            elif typ in (v.PROJECT, v.SKILL):
                project_pk, _, skill = key.partition("/")
                if (p := mine.get(project_pk)) is not None:
                    got.append({"type": typ, "object": f"{typ}:{key}", "url": p.url,
                                "name": f"{p.name}: {skill}" if typ == v.SKILL else p.name})
        out[pk] = got
    return out
