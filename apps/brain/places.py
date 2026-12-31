"""Where the fix for a finding belongs: the shortlist a run picks from, and whose list the finding is then on.

**What it affects and where it is fixed are two things.** `body.facts` names what a finding is about (`concerns`); its
`fix_in` (`BrainOutput.fix_in`) names the ONE thing that has to change, of any kind that can be changed
(`vocabulary.CHANGEABLE`): a product's area, a repository, a project, an agent, a specialty's skill. Empty is a real
answer: the finding's own subject fixes it, or nobody knows.

**A run is given a shortlist, never the graph** (`near`). What it may pick is read from canopy's own records (products,
projects, agents, the skills the sessions it read loaded), never from what other runs concluded, so a learner still
learns only from its sessions. Wide first, then narrow: whole products stand beside their areas, and `within` lists one
product's areas. The things most like the run's words come first, a little higher where its sessions touched them.

**The finding is on the list of whoever fixes it** (`homes`): the project named, the specialty whose skill it is, or
the project the product is run from (`Product.project`). Only an open project of the finding's own workspace that
everyone there reads, for a finding everyone there may read too: so it is taken from nobody who had it and shown to
nobody new (`outputs.visible_to` alone decides who reads it). Anything else has no list, and the finding stays where it
was: a home nobody looks after would lose it."""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q

from apps.agents.models import Agent, AgentProject
from apps.agents.services.projects import project_read_q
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


def homes(rows) -> dict[int, AgentProject]:
    """output id -> the project whose list it is on because the fix belongs there; none for one that stays with its
    own subject."""
    named = {o.pk: v.parse(o.fix_in) for o in rows if o.fix_in and o.capability.purpose_class == PROJECT}
    if not named:
        return {}
    slugs = {key.partition("/")[0] for typ, key in named.values() if typ == v.AREA}
    run_from = {p.slug: p for p in Product.objects.filter(project__isnull=False).only("slug", "repos", "project_id")
                } if slugs or any(typ == v.REPO for typ, _ in named.values()) else {}
    by_repo = {v.normal_repo(r): p.project_id for p in run_from.values() for r in p.repos or []}

    def of(typ: str, key: str) -> int | None:
        if typ == v.AREA:
            p = run_from.get(key.partition("/")[0])
            return p.project_id if p is not None else None
        return by_repo.get(key) if typ == v.REPO else _project_key(typ, key)

    at = {pk: of(*thing) for pk, thing in named.items()}
    closed = _kept_closer([o for o in rows if at.get(o.pk) is not None])
    held = {p.pk: p for p in _open_to_all({o.workspace_id for o in rows if o.pk in at})
            .filter(pk__in={h for h in at.values() if h is not None}).select_related("agent")}
    return {o.pk: p for o in rows if (p := held.get(at.get(o.pk))) is not None and o.pk not in closed
            and p.workspace_id == o.workspace_id and o.subject_project_id != p.pk}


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


def on_list_of(project: AgentProject) -> Q:
    """The outputs whose fix belongs in `project`, a skill of it or a product run from it (`homes` has the last word)."""
    q = Q(fix_in=f"{v.PROJECT}:{project.pk}") | Q(fix_in__startswith=f"{v.SKILL}:{concerns.skill_key(project.pk, '')}")
    for p in project.products.all():
        q |= Q(fix_in__startswith=f"{v.AREA}:{p.slug}/") | Q(
            fix_in__in=[f"{v.REPO}:{v.normal_repo(r)}" for r in p.repos or []])
    return q & Q(workspace_id=project.workspace_id, capability__purpose_class=PROJECT)


def shown(user, rows, at: dict[int, AgentProject]) -> dict[int, dict]:
    """output id -> where its fix belongs, for a reader who already reads it: `{type, object, name, url, list, said}`.
    `at` is `homes(rows)`. Left out where it is a project they do not read."""
    named = {o.pk: v.parse(o.fix_in) for o in rows if o.fix_in}
    if not named:
        return {}
    wanted = {k for thing in named.values() if (k := _project_key(*thing)) is not None} | {p.pk for p in at.values()}
    mine = {p.pk: p for p in AgentProject.objects.filter(
        project_read_q(user), pk__in=wanted, workspace_id__in=wsvc.user_workspace_slugs(user))}
    areas = {f"{a.product.slug}/{a.key}": f"{a.product.name}: {a.name}" for a in ProductArea.objects.filter(
        product__slug__in={key.partition("/")[0] for typ, key in named.values() if typ == v.AREA}).select_related("product")}
    out = {}
    for o in rows:
        if (thing := named.get(o.pk)) is None:
            continue
        typ, key = thing
        project = mine.get(_project_key(typ, key)) if _project_key(typ, key) is not None else None
        if typ in (v.PROJECT, v.SKILL) and project is None:
            continue
        name = (project.name if typ == v.PROJECT else f"{project.name}: {key.partition('/')[2]}" if typ == v.SKILL
                else areas.get(key, key))
        home = at.get(o.pk)
        home = home if home is not None and home.pk in mine else None
        out[o.pk] = {"type": typ, "object": o.fix_in, "name": name, "url": project.url if project is not None else "",
                     "list": ({"workspace": home.workspace_id, "handle": home.handle, "name": home.name,
                               "url": home.url} if home is not None else None),
                     "said": o.fix_in_by_id is not None}
    return out
