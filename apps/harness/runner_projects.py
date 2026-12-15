"""Adding a repo to a LAPTOP runner as an emdash project, from canopy-web.

A laptop runs an agent in the emdash project named after it, and routing drops a
laptop that has none (`routing.cannot_serve`, `InheritedOrder.missing_repo`).
Making that project would otherwise take a person at that Mac cloning the repo and
adding it in emdash by hand. Instead a person asks here (`RunnerProjectRequest`); the box reads
the ask off its heartbeat reply (`RunnerOut.add_projects`), clones the repo under
its own account, opens it in emdash through emdash's own Add Project dialog
(`cdp/emdash_control.mjs add-project`), checks emdash's DB says it exists, and
reports back. docs/architecture/runners.md § Adding a repo to a laptop.

An ask may instead name a folder already on the laptop (`path`, "Use a folder I
already have"): the box checks it is a checkout of the repo and uses it, never
cloning into it. `agents_for` lists the agents a laptop serves, whether it has
each one's code, and folders its owner already works in that look like it.

Cloud boxes are not asked: they clone every agent they serve on their own.
"""
from __future__ import annotations

import datetime as dt
import posixpath
import re

from django.db import transaction
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.realtime import groups
from apps.workspaces import services as wsvc

from . import runner_sync, stored_agents
from .models import Runner, RunnerAssignment, RunnerProjectRequest, WorkspaceRunnerOrder
from .routing_orders import inherited_orders

#: An emdash project name the box can also use as a folder name: no path parts,
#: no leading dash (it becomes a `git clone` argument on the box).
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
#: A repo URL the box will hand to `git clone`: https, ssh or scp-style, no
#: whitespace, never something that reads as an option.
REPO_URL_RE = re.compile(r"^(https://|ssh://|git@)[^\s]+$")

#: How much of the box's own error is kept as the reason.
DETAIL_MAX = 2000
#: A folder on the laptop: absolute, or under its home (`~/`), or a Windows drive
#: path; no control characters. The box resolves and checks it.
PATH_RE = re.compile(r"^(/|~/|[A-Za-z]:[\\/])[^\x00-\x1f]*$")
PATH_MAX = 500
#: How far back the owner's sessions are read for folder suggestions, and how many.
SUGGEST_DAYS = 90
SUGGEST_SESSIONS = 400
SUGGEST_MAX = 5


class ProjectRequestError(ValueError):
    """The ask cannot be made; the message says why, in words for the person."""


def can_add_projects(runner: Runner) -> bool:
    """Only a laptop emdash runner makes emdash projects."""
    return runner.kind == Runner.EMDASH


def name_from_repo_url(url: str) -> str:
    """`https://github.com/marshellis/bailey(.git)` → `bailey` — emdash's own
    default for a cloned repo (`extractRepoName`)."""
    tail = (url or "").strip().rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return tail[:-4] if tail.endswith(".git") else tail


def clean_path(path: str) -> str:
    """A folder the person typed or picked, checked enough to hand to the box; ''
    for none. Raises ProjectRequestError with the reason."""
    path = (path or "").strip()
    if not path:
        return ""
    if len(path) > PATH_MAX or not PATH_RE.match(path):
        raise ProjectRequestError(
            "the folder must be a full path on that computer, like /Users/you/Projects/muse "
            "or ~/Projects/muse")
    return path


def request_project(runner: Runner, *, repo_url: str, name: str = "", agent=None,
                    user=None, path: str = "") -> RunnerProjectRequest:
    """Ask `runner` to make `repo_url` its emdash project `name` (re-arming the row
    if it was asked before): from a fresh clone, or from the folder `path` already
    on it. Already held: recorded as added, nothing to do."""
    if not can_add_projects(runner):
        raise ProjectRequestError(
            "only a laptop (emdash) runner adds repos this way; a cloud box clones the "
            "agents it serves on its own")
    repo_url = (repo_url or "").strip()
    if not REPO_URL_RE.match(repo_url):
        raise ProjectRequestError(
            "the repo URL must be an https://, ssh:// or git@ address with no spaces")
    name = (name or "").strip() or name_from_repo_url(repo_url)
    if not NAME_RE.match(name):
        raise ProjectRequestError(
            f"{name!r} cannot be an emdash project name: use letters, digits, '.', '_' "
            "or '-', starting with a letter or digit")
    path = clean_path(path)
    held = name in runner.observed_projects()
    now = timezone.now()
    with transaction.atomic():
        row, _ = RunnerProjectRequest.objects.update_or_create(
            runner=runner, name=name,
            defaults={
                "repo_url": repo_url, "path": path, "agent": agent, "requested_by": user,
                "status": RunnerProjectRequest.ADDED if held else RunnerProjectRequest.PENDING,
                "detail": "already an emdash project on this runner" if held else "",
                "requested_at": now, "finished_at": now if held else None,
            },
        )
        if not held:
            runner_sync.bump(runner)
    if not held:
        # The heartbeat and `/sync` carry the ask; the ring only makes the box look sooner.
        transaction.on_commit(lambda: groups.publish(
            groups.runner_group(runner.pk), {"type": "runner.wake"}))
    return row


def owed(runner: Runner) -> list[RunnerProjectRequest]:
    """The asks this box still owes, after discharging any it already holds — the
    `add_projects` of its heartbeat reply. Observation wins over the box's own
    report: a project that exists is added, whoever made it."""
    if not can_add_projects(runner):
        return []
    pending = list(RunnerProjectRequest.objects.filter(
        runner=runner, status=RunnerProjectRequest.PENDING))
    if not pending:
        return []
    held = set(runner.observed_projects())
    done = [r.pk for r in pending if r.name in held]
    if done:
        RunnerProjectRequest.objects.filter(pk__in=done, status=RunnerProjectRequest.PENDING).update(
            status=RunnerProjectRequest.ADDED, finished_at=timezone.now(),
            detail="emdash reports the project")
    return [r for r in pending if r.pk not in done]


def report_result(runner: Runner, request_id, *, ok: bool, detail: str = "") -> RunnerProjectRequest | None:
    """The box's word on one ask. Only a PENDING ask takes it — one re-armed or
    withdrawn meanwhile is not overwritten by a stale report. A failure marks this
    ask only; it never touches the box's readiness. None: no such ask here."""
    row = RunnerProjectRequest.objects.filter(runner=runner, pk=request_id).first()
    if row is None:
        return None
    if row.status != RunnerProjectRequest.PENDING:
        return row
    # "ok" from the box still has to be true where routing looks: the project in
    # its report. Its next beat discharges it if this one raced the report.
    if ok and row.name not in runner.observed_projects():
        row.detail = ((detail or "").strip() or "added in emdash")[:DETAIL_MAX]
        row.save(update_fields=["detail"])
        return row
    row.status = RunnerProjectRequest.ADDED if ok else RunnerProjectRequest.FAILED
    row.detail = ((detail or "").strip() or ("added" if ok else "the runner could not add it"))[:DETAIL_MAX]
    row.finished_at = timezone.now()
    row.save(update_fields=["status", "detail", "finished_at"])
    return row


def _serving_agents(runner: Runner) -> list:
    """The agents whose default order lists this box: by their own order, or by
    the workspace order they follow (`inherited_orders`), whether or not the box
    has their repo yet. Stored agents need no repo and are left out."""
    ids = set(RunnerAssignment.objects.filter(runner=runner, source="", enabled=True)
              .values_list("agent_id", flat=True))
    ordered_ws = set(WorkspaceRunnerOrder.objects.filter(runner=runner, enabled=True)
                     .values_list("workspace_id", flat=True))
    if ordered_ws:
        below = ordered_ws | wsvc.descendant_slugs(ordered_ws)
        candidates = list(Agent.objects.filter(workspace_id__in=below).values_list("id", flat=True))
        for agent_id, inh in inherited_orders(candidates).items():
            if any(r.pk == runner.pk for r in [*inh.runners, *inh.missing_repo]):
                ids.add(agent_id)
    agents = Agent.objects.filter(id__in=ids).exclude(repo_url="").order_by("name")
    return [a for a in agents if not stored_agents.is_stored(a)]


def _repo_name(repo_url: str) -> str:
    return name_from_repo_url(repo_url).lower()


def folder_suggestions(runner: Runner, agents) -> dict[str, list[str]]:
    """{agent slug: folders its owner already works in on their computers that
    look like that agent's repo} — the folder (or the part of a deeper one) named
    after the repo, from the cwds of the owner's recent sessions
    (`Session.activity`). Only a hint: the box checks the folder is a checkout of
    the repo before it uses it."""
    if not runner.owner_id or not agents:
        return {}
    wanted = {a.slug: {_repo_name(a.repo_url), a.slug.lower()} for a in agents}
    since = timezone.now() - dt.timedelta(days=SUGGEST_DAYS)
    rows = (Session.objects.filter(created_by_id=runner.owner_id, updated_at__gte=since)
            .order_by("-updated_at").values_list("activity", flat=True)[:SUGGEST_SESSIONS])
    found: dict[str, list[str]] = {slug: [] for slug in wanted}
    for activity in rows:
        if not isinstance(activity, dict):
            continue
        cwds = list(activity.get("cwds") or [])
        if activity.get("cwd"):
            cwds.append(activity["cwd"])
        for cwd in cwds:
            if not isinstance(cwd, str) or not cwd.startswith("/"):
                continue
            parts = cwd.rstrip("/").split("/")
            # A git worktree of the repo is not where its main checkout lives.
            if "worktrees" in parts or ".claude" in parts:
                continue
            for slug, names in wanted.items():
                for i, part in enumerate(parts):
                    if part.lower() in names:
                        folder = posixpath.join("/", *parts[1:i + 1])
                        if folder not in found[slug] and len(found[slug]) < SUGGEST_MAX:
                            found[slug].append(folder)
                        break
    return found


def agents_for(runner: Runner, viewer=None) -> list[dict]:
    """Each agent this laptop serves: whether it has the agent's code (`ready`),
    and folders to suggest when it does not. Suggestions come from the owner's
    own sessions, so only the owner sees them; an administrator gets none."""
    if not can_add_projects(runner):
        return []
    agents = _serving_agents(runner)
    held = set(runner.observed_projects())
    missing = [a for a in agents if a.slug not in held]
    is_owner = viewer is not None and runner.owner_id is not None and viewer.pk == runner.owner_id
    suggestions = folder_suggestions(runner, missing) if is_owner else {}
    return [{
        "slug": a.slug, "name": a.name, "repo_url": a.repo_url,
        "ready": a.slug in held, "suggested_folders": suggestions.get(a.slug, []),
    } for a in agents]
