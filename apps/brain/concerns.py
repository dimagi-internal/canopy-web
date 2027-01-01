"""What a finding concerns besides its own subject: projects, agents, repos, product areas and the skills of a specialty.

One finding, shown wherever it belongs, instead of one per thing it touches. A run says it in `body.facts`
(`knowledge.vocabulary.LEARNER_STATED`), and a project's or specialty's page lists the findings that name it
(`places.about`). Naming something never opens a finding: who reads it is still
`outputs.visible_to` alone, and a reader is told the name only of a project they read (`shown`).

**The skills a session used** (`skills_used`) come from the projects connection's call log, which records each skill of
a specialty that is loaded and the turn it was loaded in (`apps/agents/specialty_upkeep.py`). A run is given them with
the session (`named_in`), and may name only a skill that a session it cites did load (`knowledge.project.check_stated`):
a specialty hears about its method from sessions that used it. A session with no turn on canopy (a terminal's) has none."""
from __future__ import annotations

from collections import defaultdict

from django.apps import apps as django_apps
from django.db.models import Q

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import project_read_q
from apps.agents.specialty_upkeep import LOADED
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.products.models import Product, ProductArea
from apps.workspaces import services as wsvc
from apps.workspaces.links import scoped_path

from . import registry
from .knowledge import vocabulary as v
from .models import BrainSource, SourceLink

#: How a whole product is named: `product:<slug>`. Not a type of the graph, which holds its repositories and areas.
PRODUCT = "product"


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


def touched_by(sources, named: dict[int, list[dict]]) -> dict[int, list[dict]]:
    """source id -> everything its session worked with that canopy knows of, `{object, name}`: the agent, the products whose
    repositories it opened pull requests in, and the projects and skills it may be `named` with (`named_in`). What a run
    that asks every question goes through."""
    sources = [s for s in sources if s.session is not None]
    agents = dict(Agent.objects.filter(pk__in={s.session.agent_id for s in sources} - {None}).values_list("pk", "slug"))
    repos = {s.pk: {v.normal_repo(str(pr.get("repo") or "")) for pr in (s.session.activity or {}).get("prs") or []
                    if isinstance(pr, dict)} - {""} for s in sources}
    around = {ws: set(registry.chain(ws)) for ws in {s.session.workspace_id for s in sources}}
    products = list(Product.objects.filter(workspace_id__in=set().union(*around.values()) if around else ()).order_by("slug"))
    out = {}
    for s in sources:
        rows = [{"object": f"{v.AGENT}:{slug}", "name": slug} for slug in [agents.get(s.session.agent_id)] if slug]
        rows += [{"object": f"{v.REPO}:{r}", "name": p.name} for p in products if p.workspace_id in around[s.session.workspace_id]
                 for r in sorted({v.normal_repo(x) for x in p.repos or []} & repos[s.pk])]
        out[s.pk] = rows + named.get(s.pk, [])
    return out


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


def product_url(p: Product) -> str:
    return scoped_path(p.workspace_id, f"/products/{p.slug}")


def agent_url(a: Agent) -> str:
    return scoped_path(a.workspace_id, f"/agents/{a.slug}")


def told(user, things) -> dict[tuple[str, str], dict]:
    """`(type, key)` -> `{name, url}` as `user` may be told of it, `url` empty where they cannot open it. A project, or a
    specialty's skill, is left out unless they read the project, and so is a learning group."""
    things = set(things)
    slugs = wsvc.user_workspace_slugs(user) if things else set()
    wanted = {int(pk) for typ, key in things if typ in (v.PROJECT, v.SKILL)
              for pk in [key.partition("/")[0]] if pk.isdecimal()}
    mine = {str(p.pk): p for p in AgentProject.objects.filter(
        project_read_q(user), pk__in=wanted, workspace_id__in=slugs)} if wanted else {}
    agents = {a.slug: a for a in Agent.objects.filter(
        workspace_id__in=slugs, slug__in=[key for typ, key in things if typ == v.AGENT])} if any(
        typ == v.AGENT for typ, _ in things) else {}
    products = list(Product.objects.filter(workspace_id__in=slugs)) if any(
        typ in (v.AREA, v.REPO) for typ, _ in things) else []
    of_repo = {v.normal_repo(r): p for p in products for r in p.repos or []}
    of_area = {f"{a.product.slug}/{a.key}": a for a in ProductArea.objects.filter(product__in=products).select_related(
        "product")} if products else {}
    out = {}
    for typ, key in things:
        if typ == v.AREA:
            a = of_area.get(key)
            out[typ, key] = ({"name": f"{a.product.name}: {a.name}", "url": product_url(a.product)} if a is not None
                             else {"name": key, "url": ""})
        elif typ == v.REPO:
            out[typ, key] = {"name": key, "url": product_url(of_repo[key]) if key in of_repo else ""}
        elif typ == v.AGENT:
            out[typ, key] = {"name": key, "url": agent_url(agents[key]) if key in agents else ""}
        elif typ in (v.PROJECT, v.SKILL):
            pk, _, skill = key.partition("/")
            if (p := mine.get(pk)) is not None:
                out[typ, key] = {"name": f"{p.name}: {skill}" if typ == v.SKILL else p.name, "url": p.url}
    return out


def shown(user, rows) -> dict[int, list[dict]]:
    """output id -> what it concerns besides its subject, `{type, object, name, url}`, for rows `user` already reads
    (`told`)."""
    named = {o.pk: _named(o) for o in rows}
    known = told(user, [thing for things in named.values() for thing in things])
    return {pk: [{"type": typ, "object": f"{typ}:{key}", **known[typ, key]} for typ, key in things if (typ, key) in known]
            for pk, things in named.items()}
