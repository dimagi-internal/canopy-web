"""Teams: closed spaces inside a workspace, for named people and agents.

A team is a `Workspace` row of kind `team` (`Workspace.TEAM`), so what reads its mail, sessions,
tasks, files and agents is the one membership authorizer (`services`). What makes it a team is that
nothing crosses its edge by itself: no role flows down into it, no access-list line, share, vault or
learning setting of the workspace above reaches it, and no tree walk names it to someone outside.
docs/architecture/teams.md.
"""
from __future__ import annotations

import json
import re
import secrets

from django.contrib.auth import get_user_model
from django.db import transaction

from . import services
from .models import SLUG_PATTERN, Workspace, WorkspaceMembership

MAX_SLUG = 64
#: What stands in for a team's slug in a record somebody outside it reads (`conceal`).
ELSEWHERE = "elsewhere"
#: Every team's slug ends like this (`_slug`), so text with no such word needs no query.
_MAYBE_TEAM = re.compile(r"[a-z0-9][a-z0-9-]*-[0-9a-f]{4}(?![a-z0-9-])")
_made: list = []


def on_made(fn):
    """Register `fn(team, by)`, run inside the transaction that makes a team: how an app above this
    one sets up its part (the agents app gives the team's people its agents)."""
    if fn not in _made:
        _made.append(fn)
    return fn


def teams_in(user, parent: str) -> list[WorkspaceMembership]:
    """The caller's memberships of the teams directly inside `parent`, by name. Only their own:
    a team they are not in is not counted, named or hinted at."""
    return list(WorkspaceMembership.objects.filter(  # authz-exempt: the caller's own rows, listed
        user=user, workspace__parent_id=parent, workspace__kind=Workspace.TEAM)
        .exclude(role=WorkspaceMembership.GUEST).select_related("workspace").order_by("workspace__display_name"))


def hidden_from(user) -> set[str]:
    """The slug of every team `user` is not in: what a list or a count must leave out for them,
    whatever else they may do where it is shown (administer the machine, hold the workspace)."""
    mine = services.user_workspace_slugs(user)
    return {t for t in Workspace.objects.filter(kind=Workspace.TEAM).values_list("slug", flat=True) if t not in mine}


def named_in(*values) -> set[str]:
    """The teams whose slug appears in the text of `values`."""
    words = set(_MAYBE_TEAM.findall(json.dumps(values, default=str)))
    return set(Workspace.objects.filter(slug__in=words, kind=Workspace.TEAM)
               .values_list("slug", flat=True)) if words else set()


def conceal(value, *, home: str, named: set[str] | None = None):
    """`value` as a record kept in workspace `home` may hold it: every team's slug but its own replaced.
    A workspace's event, settings and call logs are read by people who are in none of its teams."""
    named = (named_in(value) if named is None else named) - {home}
    if not named:
        return value
    if isinstance(value, str):
        for slug in sorted(named, key=len, reverse=True):
            value = value.replace(slug, ELSEWHERE)
        return value
    if isinstance(value, dict):
        return {conceal(k, home=home, named=named): conceal(v, home=home, named=named) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [conceal(v, home=home, named=named) for v in value]
    return value


def _slug(parent: str, name: str) -> str:
    """An unused slug for a team called `name`. Every one ends in a few random characters: a slug that
    was taken, or a "-2", would tell its maker of a team they are not in."""
    words = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "team"
    base = f"{parent}-{words}"[:MAX_SLUG - 5].strip("-")
    slug = f"{base}-{secrets.token_hex(2)}"
    while Workspace.objects.filter(slug=slug).exists():
        slug = f"{base}-{secrets.token_hex(2)}"
    assert re.match(SLUG_PATTERN, slug), slug
    return slug


def create(parent: Workspace, name: str, *, by) -> WorkspaceMembership:
    """Make a team inside `parent`, owned by `by`."""
    with transaction.atomic():
        team = Workspace.objects.create(slug=_slug(parent.slug, name), display_name=name, parent=parent,
                                        kind=Workspace.TEAM, created_by=by)
        m, _ = services.ensure_member(team, by, WorkspaceMembership.OWNER)
        for fn in _made:
            fn(team, by)
    return m


def home_of(user) -> str | None:
    """The workspace or team whose agent `user` is the login of: where that login always belongs."""
    agent = getattr(user, "agent_identity", None)
    return agent.workspace_id if agent is not None else None


def candidates(user, team: Workspace) -> list:
    """Who `user` may add to `team`: everyone (people, and agents by their own login) in a workspace
    of the same organisation `user` is in, and the logins of the team's own agents, not here yet. The
    same people `add_tree_member` takes."""
    root = services.tree_roots({team.slug})[team.slug]
    mine = services.user_workspace_slugs(user)
    here = services.member_user_ids(team)
    out = {}
    for slug, top in services.tree_roots(mine).items():
        if top != root or slug == team.slug:
            continue
        for m in services.effective_memberships(slug):
            if m.user_id not in here and m.user.is_active and m.user.email:
                out[m.user_id] = m.user
    logins = get_user_model().objects.filter(agent_identity__workspace=team, is_active=True)
    for login in logins.exclude(pk__in=here):
        out[login.pk] = login
    return sorted(out.values(), key=lambda u: u.email.lower())


def leave_with_organisation(user, root: str, *, by=None) -> list[str]:
    """`user` left a workspace: when none of the organisation's workspaces is left to them, they leave
    its teams too, with everything a membership carries (`departure.sweep`). A team keeps an owner: if
    they were the last, the longest-standing member of the highest role left takes over. Returns the teams left."""
    from . import departure  # noqa: PLC0415 — departure reads agents, which import workspaces at load

    rows = list(WorkspaceMembership.objects.filter(user=user, workspace__kind=Workspace.TEAM)  # authz-exempt: the leaver's rows
                .select_related("workspace"))
    roots = services.tree_roots({m.workspace_id for m in rows})
    # An agent's own login stays where its agent lives: that team is its place in the organisation.
    home = home_of(user)
    rows = [m for m in rows if roots[m.workspace_id] == root and m.workspace_id != home]
    if not rows:
        return []
    teams = set(Workspace.objects.filter(kind=Workspace.TEAM).values_list("slug", flat=True))
    still = services.user_workspace_slugs(user) - teams
    if root in set(services.tree_roots(still).values()):
        return []
    left = []
    for m in rows:
        team = m.workspace
        others = WorkspaceMembership.objects.filter(workspace=team).exclude(pk=m.pk)  # authz-exempt: who remains
        if m.role == WorkspaceMembership.OWNER and not others.filter(role=WorkspaceMembership.OWNER).exists():
            _promote(others)
        m.delete()
        departure.sweep(user, team.slug, by=by)
        left.append(team.slug)
    return left


def _promote(others) -> None:
    """Give the team to one of `others`: a person, never an agent's login; the highest role, then the
    longest here. With no person left it keeps no owner (`manage.py team_owner` names one)."""
    people = others.filter(user__is_active=True, user__agent_identity__isnull=True).exclude(
        role=WorkspaceMembership.GUEST)
    rank = WorkspaceMembership.ROLE_RANK
    heir = min(people, key=lambda m: (-rank[m.role], m.joined_at), default=None)
    if heir is not None:
        WorkspaceMembership.objects.filter(pk=heir.pk).update(role=WorkspaceMembership.OWNER)
