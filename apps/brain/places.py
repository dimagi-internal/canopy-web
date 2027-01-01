"""Where the fix for a finding belongs: the shortlist a run picks from, and whose list the finding is then on.

**What it affects and where it is fixed are two things.** `body.facts` names what a finding is about (`concerns`); its
`fix_in` (`BrainOutput.fix_in`) names the ONE thing that has to change, of any kind that can be changed
(`vocabulary.CHANGEABLE`): a product's area, a repository, a project, an agent, a specialty's skill. Empty is a real
answer: the finding's own subject fixes it, or nobody knows.

**A run is given a shortlist, never the graph** (`near`). What it may pick is read from canopy's own records (products,
projects, agents, the skills the sessions it read loaded), never from what other runs concluded, so a learner still
learns only from its sessions. Wide first, then narrow: whole products stand beside their areas, and `within` lists one
product's areas. The things most like the run's words come first, a little higher where its sessions touched them.

**A finding is on the list of the thing that has to change** (`homes`): the project or agent named, the specialty whose
skill it is, or the product whose part or repository it is. Nobody has to look after that thing. Its question is asked of
its owner when it has one, and of nobody when it has none: it is then only on the list. A thing is a home only in the
finding's own workspace, where everyone who reads the finding reads the thing, and only for a finding everyone there may
read: so it is taken from nobody who had it and shown to nobody new (`outputs.visible_to` alone decides who reads it).
Anywhere else the finding stays with whoever it is about, and the thing still lists it (`about`), to those who read both."""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q

from apps.agents.models import Agent, AgentProject
from apps.products.models import Product, ProductArea
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import concerns
from .knowledge import project as knowledge
from .knowledge import vocabulary as v
from .models import PROJECT, BrainOutput, BrainRun, BrainSource, LearningGroupMember, OutputLineage, SourceLink

#: How many a run is shown: fewer loses the right one, more makes it pick worse.
SHORTLIST = 10
#: How many of one product's areas `within` lists.
MOST_AREAS = 60
_WORD = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an and are as at be by for from has have in is it its not no of on or over so that the their them "
                  "then there they this to was when which who with without".split())
#: How much a word in a thing's name counts against one in its description, and how much its sessions touching it adds.
NAME_COUNTS, TOUCHED_COUNTS = 2.0, 0.5


@dataclass(frozen=True)
class Place:
    object: str
    type: str
    name: str
    about: str
    #: More words it goes by, matched like its description and not shown.
    also: str = ""
    touched: bool = field(default=False, compare=False)


def _stem(word: str) -> str:
    for end in ("ing", "ies", "es", "ed", "s"):
        if word.endswith(end) and len(word) - len(end) >= 4:
            return word[: -len(end)]
    return word


def words(text: str) -> set[str]:
    return {_stem(w) for w in _WORD.findall((text or "").lower()) if len(w) > 2 and w not in _STOP}


def rank(places: list[Place], text: str, *, limit: int = SHORTLIST) -> list[Place]:
    """The `limit` of `places` most like `text`: each shared word counts by how few of the places have it, and more in a
    name. One that shares no word is listed only when the run's sessions touched it."""
    asked = words(text)
    named = [words(p.name) for p in places]
    said = [words(f"{p.about} {p.also}") | n for p, n in zip(places, named, strict=True)]
    held: dict[str, int] = defaultdict(int)
    for s in said:
        for w in s:
            held[w] += 1

    def score(i: int) -> float:
        got = sum(math.log(1 + len(places) / held[w]) * (NAME_COUNTS if w in named[i] else 1) for w in asked & said[i])
        return got * (1 + TOUCHED_COUNTS * places[i].touched) + 0.01 * places[i].touched

    scored = sorted(((score(i), i) for i in range(len(places))), key=lambda x: (-x[0], x[1]))
    return [places[i] for s, i in scored[:limit] if s > 0]


# ---- what a run may pick -------------------------------------------------------------------------------------------

def _products(workspaces) -> list[Product]:
    return list(Product.objects.filter(workspace_id__in=workspaces).order_by("slug").prefetch_related("areas"))


def _areas(product: Product, *, touched: bool = False) -> list[Place]:
    return [Place(f"{v.AREA}:{product.slug}/{a.key}", v.AREA, f"{product.name}: {a.name}", a.description,
                  " ".join([a.key, *(a.matchers or {}).get("mcp_tools", []), *(a.matchers or {}).get("routes", [])]),
                  touched)
            for a in product.areas.all() if a.status != ProductArea.RETIRED]


def near(run: BrainRun, text: str, *, within: str = "", limit: int = SHORTLIST) -> list[Place]:
    """What a fix described by `text` may belong in, most likely first, for `run` to choose from or choose none.
    `within` (a product's slug) lists that product's areas instead, whole."""
    if not run.scope:
        return []
    below = {run.scope} | wsvc.descendant_slugs({run.scope})
    ws = Workspace.objects.filter(slug=run.scope).first()
    around = below | set(ws.ancestor_slugs() if ws is not None else ())
    products = _products(around)
    if within:
        found = [a for p in products if p.slug == within.strip().lower() for a in _areas(p)]
        first = rank(found, text, limit=MOST_AREAS)
        return (first + [a for a in found if a not in first])[:MOST_AREAS]
    read = list(BrainSource.objects.filter(pk__in=run.reads.values("source")).select_related("session"))
    repos = {v.normal_repo(str(pr.get("repo") or "")) for s in read if s.session is not None
             for pr in (s.session.activity or {}).get("prs") or [] if isinstance(pr, dict)}
    ties = set(SourceLink.objects.filter(source__in=[s.pk for s in read], subject_type=SourceLink.PROJECT_SUBJECT)
               .exclude(tier="rejected").values_list("subject", flat=True))
    used = {s.session.agent_id for s in read if s.session is not None}
    places: list[Place] = []
    for p in products:
        mine = {v.normal_repo(r) for r in p.repos or []} - {""}
        touched = bool(mine & repos)
        areas = _areas(p, touched=touched)
        inside = " ".join(f"{a.name} {a.about} {a.also}" for a in areas)
        places += [Place(f"{v.REPO}:{r}", v.REPO, p.name if len(mine) == 1 else f"{p.name} ({r})",
                         f"The whole product, for when no one part fits. {p.description}", inside, r in repos)
                   for r in sorted(mine)]
        places += areas
    places += [Place(f"{v.PROJECT}:{p.pk}", v.PROJECT, p.name, p.outcome or p.use_when, p.handle, str(p.pk) in ties)
               for p in _open_to_all(below) if (run.subject_type, run.subject) != ("project", str(p.pk))]
    places += [Place(f"{v.AGENT}:{a.slug}", v.AGENT, a.display_name, a.description, a.slug, a.pk in used)
               for a in Agent.objects.filter(workspace_id__in=around).order_by("slug")]
    loaded = concerns.skills_used([s.session_id for s in read if s.session_id])
    skills = {(p.pk, skill): p for got in loaded.values() for p, skill in got}
    places += [Place(f"{v.SKILL}:{concerns.skill_key(pk, skill)}", v.SKILL, f"{p.name}: {skill}", p.use_when, "", True)
               for (pk, skill), p in sorted(skills.items(), key=lambda x: x[0])]
    return rank(places, text, limit=limit)


def checked(fix_in: str, *, workspaces: set[str], sources=(), subject: tuple[str, str] = ("", "")) -> str:
    """`fix_in` as it is kept, "" for none and for the finding's own subject. ValueError when it is no such thing."""
    if not (fix_in or "").strip():
        return ""
    typ, key = v.parse(fix_in)
    if typ not in v.CHANGEABLE:
        raise ValueError(f"fix_in: a fix belongs in one of {', '.join(sorted(v.CHANGEABLE))}, not a {typ}")
    knowledge.check_thing(typ, key, workspaces=workspaces, sources=sources, where="fix_in")
    return "" if (typ, key) == tuple(subject) else f"{typ}:{key}"


def put(out: BrainOutput, fix_in: str, *, by, acting: dict | None = None, why: str = "") -> BrainOutput:
    """Say where `out`'s fix belongs, or that it belongs nowhere else (""): a person's word, or an agent's acting for
    its audience, which no run changes after. The caller has checked `by` may set the finding."""
    from . import findings  # noqa: PLC0415 — cycle: findings -> alike -> places

    fix_in = checked(fix_in, workspaces={out.workspace_id} | wsvc.descendant_slugs({out.workspace_id}), sources=_cited(out),
                     subject=(out.subject_type, out.subject))
    with transaction.atomic():
        out = findings._locked(out)
        was, out.fix_in, out.fix_in_by = out.fix_in, fix_in, by
        out.save(update_fields=["fix_in", "fix_in_by", "updated_at"])
    findings.record_moved(out, was, by=by, acting=acting, why=why)
    knowledge.after_commit(output_ids=[out.pk])
    return out


def _cited(out: BrainOutput) -> list[int]:
    return list(OutputLineage.objects.filter(output_kind="brain.output", output_id=str(out.pk), cited=True)
                .values_list("source_id", flat=True))


# ---- whose list it is on -------------------------------------------------------------------------------------------

def _open_to_all(workspaces):
    """The open projects of `workspaces` that everyone there reads, with what is learned about them."""
    return AgentProject.objects.filter(workspace_id__in=workspaces, visibility=AgentProject.WORKSPACE,
                                       learning_people_only=False, status__in=AgentProject.OPEN_STATUSES)


def _project_key(typ: str, key: str) -> int | None:
    pk = key.partition("/")[0]
    return int(pk) if typ in (v.PROJECT, v.SKILL) and pk.isdecimal() else None


@dataclass(frozen=True)
class Home:
    """The thing on whose list a finding is, because that is what has to change."""

    object: str                          # project:<id>, product:<slug> or agent:<slug>
    workspace: str
    name: str
    url: str
    #: Who is asked its questions; None: it has no owner, and nobody is.
    owner: int | None = None
    #: The project, where it is one: its task list can take the finding.
    project: AgentProject | None = field(default=None, compare=False)


def homes(rows) -> dict[int, Home]:
    """output id -> the thing on whose list it is because its fix belongs there; none for one that stays with its own
    subject."""
    named = {o.pk: v.parse(o.fix_in) for o in rows if o.fix_in and o.capability.purpose_class == PROJECT}
    if not named:
        return {}
    spaces, kinds = {o.workspace_id for o in rows if o.pk in named}, {typ for typ, _ in named.values()}
    products = list(Product.objects.filter(workspace_id__in=spaces)) if kinds & {v.AREA, v.REPO} else []
    by_slug = {p.slug: p for p in products}
    by_repo = {(p.workspace_id, v.normal_repo(r)): p for p in products for r in p.repos or []}
    agents = {a.slug: a for a in Agent.objects.filter(
        workspace_id__in=spaces, slug__in={key for typ, key in named.values() if typ == v.AGENT})} if v.AGENT in kinds else {}
    keys = {_project_key(typ, key) for typ, key in named.values()} - {None}
    projects = {p.pk: p for p in _open_to_all(spaces).filter(pk__in=keys).select_related("agent")} if keys else {}

    def of(o: BrainOutput) -> Home | None:
        typ, key = named[o.pk]
        if typ in (v.AREA, v.REPO):
            p = by_slug.get(key.partition("/")[0]) if typ == v.AREA else by_repo.get((o.workspace_id, key))
            return p and Home(f"{concerns.PRODUCT}:{p.slug}", p.workspace_id, p.name, concerns.product_url(p), p.owner_id)
        if typ == v.AGENT:
            a = agents.get(key)
            return a and Home(f"{v.AGENT}:{a.slug}", a.workspace_id, a.display_name, concerns.agent_url(a), a.owner_id)
        p = projects.get(_project_key(typ, key))
        return p and Home(f"{v.PROJECT}:{p.pk}", p.workspace_id, p.name, p.url, p.owner_user_id, p)

    at = {o.pk: h for o in rows if o.pk in named and (h := of(o)) is not None and h.workspace == o.workspace_id
          and h.object != f"{v.PROJECT}:{o.subject_project_id}"}
    closed = _kept_closer([o for o in rows if o.pk in at])
    return {pk: h for pk, h in at.items() if pk not in closed}


def _kept_closer(rows) -> set[int]:
    """Those of `rows` that not everyone in the workspace may read: about a project that is personal or keeps its
    learning to its people, or a learning group holding one."""
    groups = defaultdict(set)
    for g, p in LearningGroupMember.objects.filter(
            group_id__in={o.subject_group_id for o in rows if o.subject_group_id is not None}
            ).values_list("group_id", "project_id"):
        groups[g].add(p)
    of = {o.pk: groups.get(o.subject_group_id, set()) if o.subject_group_id is not None else {o.subject_project_id}
          for o in rows}
    every = {p for ps in of.values() for p in ps if p is not None}
    open_ = set(AgentProject.objects.filter(pk__in=every, visibility=AgentProject.WORKSPACE, learning_people_only=False)
                .values_list("pk", flat=True))
    return {pk for pk, ps in of.items() if not ps or not ps <= open_}


def _split(thing: str) -> tuple[str, str]:
    typ, _, key = thing.strip().partition(":")
    return (typ, key.strip().lower()) if typ == concerns.PRODUCT and key.strip() else v.parse(thing)


def _parts(typ: str, key: str) -> tuple[list[str], list[str]]:
    """What counts as `typ:key` when something names it: these objects, and every object that starts with one of these."""
    if typ == concerns.PRODUCT:
        p = Product.objects.filter(slug=key).first()
        return [f"{v.REPO}:{r}" for x in (p.repos if p else []) or [] if (r := v.normal_repo(x))], [f"{v.AREA}:{key}/"]
    return [f"{typ}:{key}"], [f"{v.SKILL}:{concerns.skill_key(key, '')}"] if typ == v.PROJECT else []


def fixed_in(thing: str) -> Q:
    """The outputs whose fix belongs in `thing` or a part of it: `product:<slug>`, or anything the graph can name."""
    exact, starts = _parts(*_split(thing))
    q = Q(fix_in__in=exact)
    for start in starts:
        q |= Q(fix_in__startswith=start)
    return q


def about(thing: str) -> Q:
    """Every output that has to do with `thing`: what it is about, what has to change, or what it names. Read from what
    each output says itself and not from the graph, which holds no task or idea (`vocabulary.OUTPUT_TYPES`)."""
    typ, key = _split(thing)
    exact, starts = _parts(typ, key)
    q = fixed_in(thing)
    for said in [f'"{x}"' for x in exact] + [f'"{x}' for x in starts]:
        q |= Q(body__facts__icontains=said)
    for x in exact:
        part, _, name = x.partition(":")
        if part == v.REPO:
            q |= Q(body__fix_belongs__repo__iexact=name) | Q(body__fix_belongs__repo__iendswith=f"/{name}")
        elif part == v.AGENT:
            q |= Q(body__fix_belongs__agent__iexact=name)
    if typ in (v.PROJECT, v.GROUP):
        q |= Q(subject_type=typ, subject=key)
    elif typ == v.AGENT:
        q |= Q(subject_type=typ, subject__in=[str(pk) for pk in Agent.objects.filter(slug=key).values_list("pk", flat=True)])
    return q


def shown(user, rows, at: dict[int, Home]) -> dict[int, dict]:
    """output id -> where its fix belongs, for a reader who already reads it: `{type, object, name, url, list, said}`.
    `at` is `homes(rows)`. Left out where it is a project they do not read."""
    named = {o.pk: v.parse(o.fix_in) for o in rows if o.fix_in}
    told = concerns.told(user, named.values())
    out = {}
    for o in rows:
        thing = named.get(o.pk)
        if thing is None or thing not in told:
            continue
        home = at.get(o.pk)
        out[o.pk] = {"type": thing[0], "object": o.fix_in, **told[thing],
                     "list": ({"object": home.object, "workspace": home.workspace, "name": home.name, "url": home.url}
                              if home is not None else None),
                     "said": o.fix_in_by_id is not None}
    return out
