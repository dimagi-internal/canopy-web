"""The workspace authorizer — the ONE place that decides who is in a workspace
and at what role (`member_role` / `is_member` / `membership`, the read scopes,
`creation_workspace`), plus the member mutations guarded against stranding a
workspace without an owner, and the only paths that create a membership
(`ensure_member`, `_grant`). `tests/test_workspace_authorizer_is_sole_gate.py`
pins the read side here.

How someone gets into a workspace (docs/architecture/access.md, "Getting into
a workspace"): they create it, an admin invites them and they accept
(`invites`), or they REQUEST an invitation (`access_requests`, open to people
whose login email is at one of the workspace's `access_request_domains`) and an
admin or owner approves it. Nothing joins anyone automatically: a domain match
makes a workspace REQUESTABLE, never joined.

Elsewhere in this package: `links` (addresses under `/w/<ws>/`), `invites`,
`login_gate` (who may sign in or create a workspace), `access_requests`,
`notifications` (the shared email plumbing) and `vault` (the tenant's shared
vault).
"""
from __future__ import annotations

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.api.errors import ProblemError

from . import guests, links, request_memo
from .models import (
    MAX_DEPTH,
    Workspace,
    WorkspaceInvite,
    WorkspaceMembership,
    ancestor_chains,
)
from .tree import current as current_tree

DEFAULT_WORKSPACE_SLUG = "dimagi"
DEFAULT_WORKSPACE_NAME = "Dimagi"


def allowed_domains() -> list[str]:
    raw = getattr(settings, "AUTH_ALLOWED_EMAIL_DOMAIN", "") or ""
    return [d.strip().lower() for d in raw.split(",") if d.strip()]


def _email_domain(email: str) -> str:
    email = (email or "").strip().lower()
    return email.rsplit("@", 1)[-1] if "@" in email else ""


def ensure_default_workspace() -> Workspace | None:
    """Return the default workspace, creating it (owned by the first superuser,
    else the first user) on first call. Returns None if there are no users yet
    (a fresh DB) — there is nothing to scope then."""
    ws = Workspace.objects.filter(slug=DEFAULT_WORKSPACE_SLUG).first()
    if ws is not None:
        return ws
    User = get_user_model()
    # Never the live probe's dedicated user (apps/host_grants/live_probe.py): on a
    # fresh deployment it can be the first row, and it must own nothing.
    probe = (getattr(settings, "CANOPY_HOST_PROBE_USERNAME", "") or "").strip()
    candidates = User.objects.exclude(username=probe) if probe else User.objects.all()
    owner = (
        candidates.filter(is_superuser=True).order_by("id").first()
        or candidates.order_by("id").first()
    )
    if owner is None:
        return None
    ws = Workspace.objects.create(
        slug=DEFAULT_WORKSPACE_SLUG,
        display_name=DEFAULT_WORKSPACE_NAME,
        created_by=owner,
        # Who may ASK to be invited — not who is in. Approval stays a person's
        # (auto-approve is off). The org default is the one workspace seeded
        # with a domain list; `create_workspace` never sets one.
        access_request_domains=allowed_domains(),
    )
    ensure_member(ws, owner, WorkspaceMembership.OWNER)
    return ws


def ensure_member(
    ws: Workspace, user, role: str = WorkspaceMembership.EDITOR, *, provisioned_by_app=None,
) -> tuple[WorkspaceMembership, bool]:
    """get_or_create — CREATE-ONLY: an existing member's role is never raised
    or lowered by this call, in either direction. `provisioned_by_app` (an
    `apps.tokens.models.AppCredential`) is recorded ONLY on create, so it
    marks provenance for an app-provisioned grant specifically —
    never retroactively attached to a pre-existing organic membership.
    Returns `(membership, created)` so a caller can
    tell whether it actually granted something worth logging."""
    m, created = WorkspaceMembership.objects.get_or_create(
        workspace=ws, user=user,
        defaults={"role": role, "provisioned_by_app": provisioned_by_app},
    )
    return m, created


#: A guest's row (`WorkspaceMembership.GUEST`) is not a membership to any reader here unless
#: the caller opts in with `include_guests=True`: every gate, listing and fan-out built on
#: these readers treats a guest as outside the workspace by default. Only code written for
#: guests opts in (`guest_scope`, the app routes, the members list).
_GUEST = WorkspaceMembership.GUEST


def _rows(**filters):
    """`WorkspaceMembership` rows, never a guest's — the fail-safe default every reader uses."""
    return WorkspaceMembership.objects.filter(**filters).exclude(role=_GUEST)


def _direct_slugs(user, role: str | None = None) -> set[str]:
    qs = _rows(user=user)
    if role is not None:
        qs = qs.filter(role=role)
    return set(qs.values_list("workspace_id", flat=True))


def descendant_slugs(slugs: set[str], *, teams: bool = False) -> set[str]:
    """Every workspace strictly BELOW any of `slugs` in the tree; see `descendant_map` for `teams`."""
    below = descendant_map(slugs, teams=teams)
    return set().union(*below.values()) - set(slugs) if below else set()


def descendant_map(slugs, *, teams: bool = False) -> dict[str, set[str]]:
    """{slug: every workspace strictly below it}, for each of `slugs` — one walk
    down the tree for all of them, not one per slug.

    TEAMS are left out unless the caller says `teams=True`, so anything that reads or names
    "this workspace and below" stays out of them without knowing they exist. Say it only where
    the answer is then cut to the caller's own memberships, or for machinery that serves a
    team's agents and shows nobody anything (routing, mail domains, holds).
    `tests/test_team_tree_walks.py` lists every caller that says it, and why.

    Breadth-first over the tree read once (`tree.current`), bounded by `MAX_DEPTH`
    and a seen-set so a corrupted cycle terminates."""
    slugs = set(slugs)
    if not slugs:
        return {}
    tree = current_tree()
    children: dict[str, set[str]] = {}
    seen = set(slugs)
    frontier = set(slugs)
    for _ in range(MAX_DEPTH):
        if not frontier:
            break
        nxt: set[str] = set()
        for parent in frontier:
            for slug in tree.children(parent, teams=teams):
                children.setdefault(parent, set()).add(slug)
                if slug not in seen:
                    nxt.add(slug)
        seen |= nxt
        frontier = nxt
    out: dict[str, set[str]] = {}
    for root in slugs:
        below: set[str] = set()
        stack = [root]
        while stack:
            for child in children.get(stack.pop(), ()):
                if child != root and child not in below:
                    below.add(child)
                    stack.append(child)
        out[root] = below
    return out


def with_ancestors(slugs) -> set[str]:
    """`slugs` and every workspace ABOVE any of them: the workspaces whose
    grant (a share) reaches one of `slugs`, since a grant to a workspace covers
    the ones below it. From the tree read once (`tree.current`).

    A TEAM has nothing above it here: a grant to the workspace it sits in does not reach
    inside it, the same closed edge `descendant_map` keeps going down."""
    slugs = set(slugs)
    tree = current_tree()
    parents = {s: tree.parent[s] for s in slugs if s in tree and not tree.is_team(s)}
    out = set(slugs)
    for chain in ancestor_chains(parents).values():
        out.update(chain)
    return out


def same_space(a: str, b: str) -> bool:
    """May something in workspace `a` be tied to something in `b` (an agent to a project, a recipe
    to an agent)? Inside one organisation, yes; across a TEAM's edge, never, in either direction:
    the tie itself would show one side to the other's people."""
    if a == b:
        return True
    roots = tree_roots({a, b})
    return roots[a] == roots[b] and not Workspace.objects.filter(slug__in=(a, b), kind=Workspace.TEAM).exists()


def subtree(root: Workspace, visible=None) -> list[tuple[Workspace, int]]:
    """`root` and the descendants `visible` admits, depth-first in tree order,
    each with its depth below `root` (0 = root). A workspace whose parent is
    hidden hangs under its nearest visible ancestor, so a reader who holds a
    grandchild but not the child still sees it in place. Without `visible`, every
    workspace below and no team: only a rule about the reader may admit one."""
    below = descendant_slugs({root.slug}, teams=visible is not None)
    slugs = {root.slug} | {s for s in below if visible is None or visible(s)}
    rows = list(Workspace.objects.filter(slug__in=below))
    # Every ancestor that matters is in `rows` or is `root`: one read for the tree.
    chains = ancestor_chains({ws.slug: ws.parent_id for ws in rows})
    by_parent: dict[str, list[Workspace]] = {}
    for ws in rows:
        if ws.slug not in slugs:
            continue
        parent = next((a for a in chains[ws.slug] if a in slugs), root.slug)
        by_parent.setdefault(parent, []).append(ws)
    out: list[tuple[Workspace, int]] = []

    def walk(ws: Workspace, depth: int) -> None:
        out.append((ws, depth))
        for child in sorted(by_parent.get(ws.slug, []), key=lambda w: w.display_name.lower()):
            walk(child, depth + 1)

    walk(root, 0)
    return out


def _better(a: str | None, b: str | None) -> str | None:
    """The higher-ranked of two roles (either may be None)."""
    rank = WorkspaceMembership.ROLE_RANK
    if a is None:
        return b
    if b is None:
        return a
    return a if rank[a] >= rank[b] else b


def inherited_roles(user, direct: dict[str, str] | None = None) -> dict[str, str]:
    """{slug: role} for every workspace `user` holds a role in BY INHERITANCE:
    the descendants of a workspace where they are an owner or an admin
    (`WorkspaceMembership.INHERITS_DOWN`), each at the best such role held on
    any of its ancestors. What the tree grants — see `Workspace.parent`.

    `direct` is the caller's {slug: role} rows when already in hand (saves the
    query)."""
    if direct is None:
        direct = dict(_rows(user=user).values_list("workspace_id", "role"))
    return _inherited_roles_of({user.pk: direct})[user.pk]


def _inherited_roles_of(direct: dict[int, dict[str, str]]) -> dict[int, dict[str, str]]:
    """`inherited_roles` for many users at once, from each one's direct
    {slug: role} rows: one walk down the tree for all of them.

    Breadth-first over the tree read once (`tree.current`), bounded by `MAX_DEPTH`
    and a seen-set per user so a corrupted cycle terminates."""
    inherits = WorkspaceMembership.INHERITS_DOWN
    tree = None
    out: dict[int, dict[str, str]] = {uid: {} for uid in direct}
    # What each workspace passes to its children, per user: its own inheriting
    # role, or what it inherited, whichever ranks higher.
    frontier = {uid: {s: r for s, r in rows.items() if r in inherits} for uid, rows in direct.items()}
    seen = {uid: set(f) for uid, f in frontier.items()}
    for _ in range(MAX_DEPTH):
        parents = set().union(*frontier.values()) if frontier else set()
        if not parents:
            break
        # A team inherits nothing: it is not a step down from anywhere (`Workspace.TEAM`).
        tree = tree or current_tree()
        children = [(c, p) for p in parents for c in tree.children(p, teams=False)]
        nxt: dict[int, dict[str, str]] = {}
        for uid, carry in frontier.items():
            step: dict[str, str] = {}
            for slug, parent in children:
                if parent not in carry or slug in seen[uid]:
                    continue
                got = carry[parent]
                out[uid][slug] = got
                own = direct[uid].get(slug)
                step[slug] = _better(got, own if own in inherits else None)
            seen[uid] |= set(step)
            if step:
                nxt[uid] = step
        frontier = nxt
    return out


def agent_slugs_of(user_ids) -> dict[int, str]:
    """user id -> the slug of the agent that account is the login of, in one query."""
    return dict(get_user_model().objects.filter(pk__in=list(user_ids), agent_identity__isnull=False)
                .values_list("pk", "agent_identity__slug"))


def inherited_owner_slugs(user) -> set[str]:
    """Workspaces `user` OWNS by inheritance: descendants of a workspace they
    directly own."""
    rank = WorkspaceMembership.ROLE_RANK
    return {s for s, r in inherited_roles(user).items() if rank[r] >= rank[WorkspaceMembership.OWNER]}


def user_workspace_slugs(user) -> set[str]:
    """Every workspace `user` may act within: direct memberships plus the
    descendants of workspaces they own or administer. Never a workspace they are only a
    guest of."""
    if not getattr(user, "pk", None):
        return set()
    return set(_raw_roles_of([user.pk])[user.pk])


def is_member(user, slug: str, *, include_guests: bool = False) -> bool:
    """Is `user` in `slug`? A guest is not, unless the caller opts in (`include_guests`)."""
    return membership(user, slug, include_guests=include_guests) is not None


def _inherited_role(user, workspace_id: str) -> str | None:
    """The best role `user` holds on any ANCESTOR of `workspace_id` that flows
    down (`INHERITS_DOWN`), or None."""
    tree = current_tree()
    parent = tree.parent.get(workspace_id)
    if not parent or tree.is_team(workspace_id):
        return None
    roles = WorkspaceMembership.objects.filter(
        user=user, workspace_id__in=ancestor_chains({workspace_id: parent})[workspace_id],
        role__in=WorkspaceMembership.INHERITS_DOWN,
    ).values_list("role", flat=True)
    best = None
    for role in roles:
        best = _better(best, role)
    return best


def membership(user, workspace, *, include_guests: bool = False):
    """The caller's membership row, lowered to their acting cap (`role_cap`) when one is
    set — see `_uncapped_membership` for the row itself. None for a guest unless
    `include_guests`: only code written for guests reads their row (and then their scope)."""
    from . import role_cap

    row = _uncapped_membership(user, workspace, include_guests=include_guests)
    cap = role_cap.cap_of(user)
    lowered = role_cap.capped_role(row.role if row is not None else None, cap)
    if row is None or lowered == row.role:
        return row
    # SYNTHETIC and unsaved, like an inherited row: a capped caller acts on no row.
    synthetic = WorkspaceMembership(workspace=row.workspace, user=user, role=lowered)
    synthetic.inherited = True
    return synthetic


def _uncapped_membership(user, workspace, *, include_guests: bool = False):
    """The caller's `WorkspaceMembership` ROW in `workspace`, or `None`.

    `member_role` answers the question; this returns the row, for the workspace
    admin surface that needs to act on the membership it just authorized (read
    its `workspace`, change its role, remove it). Kept here beside the other
    readers so that "am I in this workspace?" has exactly one implementation no
    matter which of the two shapes the caller needs —
    `tests/test_workspace_authorizer_is_sole_gate.py` enforces that.

    `select_related("workspace")` because every caller that wants the row wants
    the tenant with it.
    """
    workspace_id = workspace.pk if hasattr(workspace, "pk") else workspace
    row = (
        WorkspaceMembership.objects.select_related("workspace")
        .filter(user=user, workspace_id=workspace_id)
        .first()
    )
    if row is not None and row.role == _GUEST and not include_guests:
        row = None  # fail-safe: a guest is outside the workspace to every gate that did not opt in
    if row is not None and row.role == WorkspaceMembership.SUPERUSER:
        return row  # the top role: nothing inherited can outrank it
    # An owner or admin of any ancestor is an owner or admin here (see
    # `Workspace.parent`). This outranks a weaker DIRECT row — an org admin who
    # also holds `viewer` on a division is still its admin. The returned row is
    # SYNTHETIC and unsaved (`inherited = True`): callers read `.role` /
    # `.workspace` off it, and anything that would persist or delete it must
    # check `inherited` first — there is no row to change; the grant lives on
    # the ancestor.
    up = _inherited_role(user, workspace_id)
    rank = WorkspaceMembership.ROLE_RANK
    if up is not None and (row is None or rank[up] > rank[row.role]):
        ws = row.workspace if row is not None else Workspace.objects.get(slug=workspace_id)
        synthetic = WorkspaceMembership(workspace=ws, user=user, role=up)
        synthetic.inherited = True
        return synthetic
    return row


def member_roles(user) -> dict[str, str]:
    """`member_role` for EVERY workspace the user is in, at once: {slug: role}.

    The same answer `membership` gives one workspace at a time — a direct row's
    role, except that owning or administering any ancestor makes you that here,
    outranking a weaker direct row — from one query for the direct rows and one
    per tree level for the inherited roles, instead of several queries per
    workspace. Built for the paths that ask it of every workspace on every poll
    (`runner_tenant_slugs`)."""
    if not getattr(user, "is_authenticated", False) and not getattr(user, "pk", None):
        return {}
    return member_roles_of([user])[user.pk]


def member_roles_of(users) -> dict[int, dict[str, str]]:
    """`member_roles` for MANY users at once: {user_id: {slug: role}}, in one
    query for the direct rows and one per tree level — however many users.

    For a view that judges many people at once (the agent topology asks every
    agent's login about every other agent, the roster every member): read every
    role here once, then answer each question from the result with
    `permissions.role_allows`, instead of asking `member_role` per pair.
    `tests/test_member_roles_parity.py` holds it to `membership()`'s answers."""
    from . import role_cap

    users = {u.pk: u for u in users if getattr(u, "pk", None)}
    raw = _raw_roles_of(users)
    out: dict[int, dict[str, str]] = {}
    for uid, roles in raw.items():
        cap = role_cap.cap_of(users[uid])
        out[uid] = {slug: role_cap.capped_role(role, cap) for slug, role in roles.items()} if cap else dict(roles)
    return out


def _raw_roles_of(user_ids) -> dict[int, dict[str, str]]:
    """Each user's {slug: role} BEFORE any acting cap: their direct rows, each raised to
    the best owner or admin role held on an ancestor. Read once per request per person
    (`request_memo`): one query for the direct rows of everyone not read yet, and the
    tree. Read-only: callers copy before changing."""
    out: dict[int, dict[str, str]] = {}
    missing: list[int] = []
    for uid in set(user_ids):
        kept = request_memo.lookup(("roles", uid))
        if kept is request_memo.MISSING:
            missing.append(uid)
        else:
            out[uid] = kept
    if missing:
        direct: dict[int, dict[str, str]] = {uid: {} for uid in missing}
        for uid, slug, role in (_rows(user_id__in=missing)
                                .values_list("user_id", "workspace_id", "role")):
            direct[uid][slug] = role
        for uid, inherited in _inherited_roles_of(direct).items():
            roles = dict(direct[uid])
            for slug, role in inherited.items():
                roles[slug] = _better(roles.get(slug), role)
            out[uid] = roles
            request_memo.store(("roles", uid), roles)
    return out


def member_role(user, workspace, *, include_guests: bool = False) -> str | None:
    """The caller's role in `workspace` (a `Workspace` or a bare slug), or
    `None` if they are not a member at all.

    The single place a ROLE — as opposed to bare membership — is read, so every
    gate that distinguishes viewer from editor agrees on where that comes from.
    `is_member(user, slug)` is exactly `member_role(...) is not None`; it stays
    because most call sites only need the boolean and reading it as one is
    clearer than comparing against None.

    Takes a bare `user` rather than a request so the request-free service
    layers (notably `apps/harness/schedule_services.py`, which the MCP tools
    call directly) can use the same reader the Ninja handlers do — the MCP
    invariant is that both surfaces run through one implementation, and an
    authorization check is the last thing that should have two.

    None for a guest unless `include_guests` — see `guest_scope` for what a guest holds."""
    if include_guests or not getattr(user, "pk", None):
        m = membership(user, workspace, include_guests=include_guests)
        return m.role if m else None
    # The same answer `membership` gives (`tests/test_bulk_authz_parity.py`), read from
    # the caller's role map: kept for the request, so a gate asked per agent or per
    # workspace costs nothing after the first.
    slug = workspace.pk if hasattr(workspace, "pk") else workspace
    return member_roles(user).get(slug)


def guest_scope(user, workspace) -> dict:
    """What `user` is a GUEST of `workspace` for (`{"apps": {key: app role or roles}}`), or `{}` when
    they are not a guest there — a full member (direct or inherited) is never read as a guest,
    so this cannot narrow anyone. The one reader of a guest's scope."""
    m = membership(user, workspace, include_guests=True)
    if m is None or m.role != _GUEST:
        return {}
    return m.scope or {}


def guest_app_roles(user, workspace, app_key: str) -> list[str]:
    """The app roles a guest of `workspace` holds in its app `app_key` ([] for none)."""
    return guests.app_roles((guest_scope(user, workspace).get("apps") or {}).get(app_key))


def guest_scopes(user) -> dict[str, dict]:
    """{workspace slug: scope} for every workspace `user` is ONLY a guest of — what the
    shell shows them. A workspace they are a full member of (directly or by inheritance)
    is left out. Read once per request (`request_memo`): every build of the session read rule
    asks it (`access._guest_app_q`)."""
    if not getattr(user, "pk", None):
        return {}
    return request_memo.memo(("guest_scopes", user.pk), lambda: _read_guest_scopes(user))


def _read_guest_scopes(user) -> dict[str, dict]:
    rows = dict(WorkspaceMembership.objects.filter(user=user, role=_GUEST).values_list("workspace_id", "scope"))
    if not rows:
        return {}
    full = member_roles(user)
    return {slug: scope or {} for slug, scope in rows.items() if slug not in full}


def app_landing(user) -> str | None:
    """The page `/` and `/home` open for `user`, when that is not Home: their one app.

    When a person's ONLY standing anywhere is one app-member scope naming exactly one app,
    that app is all of canopy they can use, so they land in it (`/w/<ws>/apps/<key>/`).
    Anyone with a full membership, or app-member standing in more than one app or workspace,
    gets None (Home). The one rule for the landing: the shell's `/` and `/home` read it from
    `/api/me/` (`MeOut.landing`), never a copy of it."""
    scopes = guest_scopes(user)
    if len(scopes) != 1 or member_roles(user):
        return None
    slug, scope = next(iter(scopes.items()))
    apps = [k for k, role in (scope.get("apps") or {}).items() if guests.app_roles(role)]
    if len(apps) != 1:
        return None
    return links.scoped_path(slug, f"/apps/{apps[0]}/")


def has_role_at_least(user, workspace, minimum: str) -> bool:
    """Does the caller hold `minimum` or better in `workspace`?

    Reads the ladder off `WorkspaceMembership.ROLE_RANK` rather than a
    hand-written set per call site, so adding a role between two existing ones
    does not silently widen a gate that happened to spell out its members."""
    role = member_role(user, workspace)
    if role is None:
        return False
    return WorkspaceMembership.ROLE_RANK.get(role, -1) >= WorkspaceMembership.ROLE_RANK[minimum]


def tree_roots(slugs) -> dict[str, str]:
    """`{slug: root}` — the top of each workspace's tree (its organisation).

    From the tree read once (`tree.current`), bounded by `MAX_DEPTH` like
    `ancestor_slugs`, so a corrupted cycle degrades to a truncated walk rather than
    a hang. A slug with no row is its own root (fails toward "a separate tenant")."""
    slugs = set(slugs)
    if not slugs:
        return {}
    parent = current_tree().parent
    out: dict[str, str] = {}
    for slug in slugs:
        cur, seen = slug, {slug}
        while parent.get(cur) and parent[cur] not in seen and len(seen) <= MAX_DEPTH + 1:
            cur = parent[cur]
            seen.add(cur)
        out[slug] = cur
    return out


def covering_pins(slugs) -> list[str]:
    """The fewest of `slugs` whose pinned reads (`pinned_read_scope`) together
    cover all of them: each one with no ANCESTOR among `slugs`. For ada@ in
    dimagi, connect and marshellis → [dimagi, marshellis] — one read per
    organisation when the caller is in its root. Sorted."""
    slugs = set(slugs)
    tree = current_tree()
    chains = ancestor_chains({s: tree.parent.get(s) for s in slugs})
    return sorted(s for s in slugs if not (set(chains[s]) & slugs))


class WorkspaceRequired(ProblemError):
    """422: an UNPINNED read by a caller whose workspaces span more than one
    tenant tree. The union of their memberships would mix organisations
    (Dimagi's work with a family's), so the read must name one.

    A `ProblemError`, so a Ninja handler renders it as problem+json with no
    try/except; the MCP tools that call the services directly turn it into a
    `ToolError` (`apps/mcp/tools/sessions.py`)."""

    TYPE = "https://canopy-web.dimagi.com/problems/workspace-required"

    def __init__(self, slugs) -> None:
        roots = tree_roots(slugs)
        trees: dict[str, list[str]] = {}
        for slug, root in roots.items():
            trees.setdefault(root, []).append(slug)
        trees = {r: sorted(v) for r, v in sorted(trees.items())}
        listed = "; ".join(f"{r}: {', '.join(v)}" for r, v in trees.items())
        tops = covering_pins(roots)
        detail = (
            f"your workspaces span {len(trees)} organisations ({listed}), and a read "
            "that names no workspace would mix them. Name one: /api/w/<workspace>/… "
            "(the MCP tools take `workspace`; the canopy CLI reads CANOPY_WEB_WORKSPACE). "
            "A pinned read covers the workspaces below the pin that you belong to, so "
            f"one read per organisation is enough: {', '.join(tops)}"
        )
        # `pins`: the fewest pinned reads that together cover every one of the
        # caller's workspaces (`covering_pins`) — what a client loops over.
        super().__init__(422, "Workspace required", type_=self.TYPE, detail=detail,
                         extras={"workspaces": sorted(roots), "trees": trees, "pins": tops})
        self.detail = detail

    def __str__(self) -> str:
        return self.detail


def pinned_read_scope(user, pinned: str) -> set[str]:
    """What a read PINNED to `pinned` spans: that workspace plus every workspace
    BELOW it the caller is in (directly, or by owning an ancestor): a pinned
    read of W returns W plus every descendant of W that the caller is a member of.

    `dimagi` covers `connect` for anyone in both, so one pinned read answers the
    whole organisation; `connect` does not cover `dimagi` (nothing above the pin);
    a root's subtree never reaches another root, so organisations still never
    mix. A descendant the caller is NOT in stays out — the pin widens to the
    caller's own memberships, never past them.

    Reads only. A write pinned to W lands in exactly W (`creation_workspace`), and
    a bulk write is scoped by `write_scope` — exactly the pin."""
    below = descendant_slugs({pinned}, teams=True)  # cut to the caller's own memberships below
    if not below or user is None or not getattr(user, "is_authenticated", False):
        return {pinned}
    return {pinned} | (below & user_workspace_slugs(user))


def read_scope(user, pinned: str | None = None) -> set[str]:
    """The workspaces a LIST or SEARCH may span for `user` — the read rule
    (workspaces must be specified — workspace confusion must not be possible;
    a pinned read covers the workspaces below the pin).

    * pinned → that workspace and the caller's workspaces below it
      (`pinned_read_scope`; the caller already proved membership of the pin:
      `WorkspaceResolveMiddleware`, or the MCP `workspace` argument);
    * unpinned, and every membership sits in ONE tree (dimagi + connect) → the
      union: within one organisation it is that org's own data;
    * unpinned, memberships in MORE THAN ONE tree (dimagi + marshellis) →
      `WorkspaceRequired` (422). Fails closed: nothing is guessed.

    By-id reads do NOT use this — see `member_scope`. Reading an object you are
    a member of by its id mixes nothing; a list across organisations does."""
    if pinned:
        return pinned_read_scope(user, pinned)
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    slugs = user_workspace_slugs(user)
    if len(slugs) > 1 and len(set(tree_roots(slugs).values())) > 1:
        raise WorkspaceRequired(slugs)
    return slugs


def write_scope(user, pinned: str | None = None) -> set[str]:
    """The workspaces a BULK WRITE may touch (clear every shareout, reset every
    session, flip a narrative's visibility across its rows): pinned → exactly
    that workspace, never the ones below it — "clear my shareouts" pinned to
    `dimagi` must not wipe `connect`'s. Unpinned → `read_scope` (one tree's
    union, or the 422 for a caller in several)."""
    if pinned:
        return {pinned}
    return read_scope(user)


def tree_scope(user, home: str) -> set[str]:
    """For a view of ONE object whose subject spans workspaces (a huddle's or a
    thread's members live in several): the caller's memberships in `home`'s
    tenant tree, `home` included. By-id, so it never refuses; it never crosses
    into another tree. Lists do not use it — a pinned list takes the read rule
    (`read_scope`), which already covers the workspaces below the pin."""
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    slugs = user_workspace_slugs(user) | {home}
    roots = tree_roots(slugs)
    return {s for s in slugs if roots[s] == roots[home]}


def member_scope(user, pinned: str | None = None) -> set[str]:
    """Every workspace `user` may act within, never refused — for a BY-ID gate
    (`obj.workspace_id in member_scope(...)`) and for system paths that are not
    a read of tenant data (routing, runners, the workspace switcher). Pinned →
    that workspace and the caller's workspaces below it (`pinned_read_scope`),
    the same span a pinned LIST has — so a row a pinned list shows is always one
    the by-id gate admits (were it exactly the pin, `/api/w/dimagi/agents/hal`
    would 404 though `dimagi`'s agent list showed hal, in `connect`, and a
    `dimagi`-pinned write couldn't name a `connect` task).
    Never wider than unpinned (still only the caller's memberships); a bulk write
    stays `write_scope`, exactly the pin, and each object's role check is its own."""
    if pinned:
        return pinned_read_scope(user, pinned)
    if user is None or not getattr(user, "is_authenticated", False):
        return set()
    return user_workspace_slugs(user)


def _read_pin(request) -> str | None:
    """The workspace a request's LIST reads are pinned to: the `/api/w/{ws}/`
    pin, else — for a host site acting for its visitor (a delegated token)
    — the site's own workspace, which is the only one it may act in
    (`apps.embedding.delegation`). A site is one tenant's; its visitor being in
    several must not make its chat feed refuse or mix them.

    The URL pin was membership-checked by `WorkspaceResolveMiddleware`; the
    site's workspace is checked by the callers below (`_site_outsider`)."""
    pinned = getattr(request, "workspace_slug", None)
    if pinned:
        return pinned
    return getattr(getattr(request, "delegated_app", None), "workspace_id", None) or None


def _site_outsider(request, pin: str | None) -> bool:
    """A site pinned the read to its workspace, and its visitor is not a member
    of it: the read reaches nothing (fails closed)."""
    if not pin or getattr(request, "workspace_slug", None):
        return False
    user = getattr(request, "user", None)
    return user is None or not getattr(user, "is_authenticated", False) or not is_member(user, pin)


def request_workspace_slugs(request) -> set[str]:
    """The workspace slugs a LIST or SEARCH on THIS request may span — the
    single place a flat (`/api/…`) handler gets its tenant scope, so scoping
    can't drift per endpoint. `read_scope` is the rule: pinned → that workspace
    and the caller's workspaces below it; unpinned → the caller's memberships
    when they sit in one tenant tree, else a 422 (`WorkspaceRequired`) naming
    them; empty for anonymous callers. A host site acting for its visitor
    reads exactly the site's workspace (a site is one tenant's).

    Filter list querysets by `workspace_id__in=request_workspace_slugs(request)`.
    Gate a by-id read/mutation with `obj.workspace_id in request_member_slugs(request)`
    instead: that never refuses. Scope a BULK write by `request_write_slugs`.
    Either way this is the hard tenant boundary: data outside the caller's
    workspaces is unreachable."""
    pin = _read_pin(request)
    if _site_outsider(request, pin):
        return set()
    if pin and not getattr(request, "workspace_slug", None):
        return {pin}  # a site's own workspace: exactly it
    return read_scope(getattr(request, "user", None), pin)


def request_write_slugs(request) -> set[str]:
    """`write_scope` for a request: the workspaces a BULK write on it may touch —
    pinned → exactly the pin (never the workspaces below it); unpinned → the read
    rule. Narrow it by role with `perms.request_slugs_with`."""
    pin = _read_pin(request)
    if _site_outsider(request, pin):
        return set()
    return write_scope(getattr(request, "user", None), pin)


def each_organisation(request, read):
    """A USER-LEVEL view (`/api/me/…`): `read()` once per organisation the
    caller is in, the results concatenated — the caller's own list across every
    workspace, side by side. Each run is an ordinary pinned list read (the pin
    is a covering pin, `covering_pins`, which the caller belongs to), so every
    route's own read rule applies unchanged and no query ever joins two trees.
    Rows already carry their workspace; re-sort the result if order matters.

    Already pinned (`/api/w/<ws>/me/…`, or a host site acting for its
    visitor) → one run, exactly as the list would take it."""
    if _read_pin(request):
        return list(read())
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return []
    out = []
    try:
        for pin in covering_pins(user_workspace_slugs(user)):
            request.workspace_slug = pin
            out.extend(read())
    finally:
        request.workspace_slug = None
    return out


def request_member_slugs(request) -> set[str]:
    """The by-id twin of `request_workspace_slugs`: pinned → that workspace,
    else every membership, never refused (`member_scope`)."""
    return member_scope(getattr(request, "user", None), getattr(request, "workspace_slug", None))


def request_workspace_slugs_at_least(request, minimum: str) -> set[str]:
    """The subset of `request_write_slugs` where the caller holds `minimum`
    or better — the WRITE scope a bulk mutation filters by.

    `request_workspace_slugs` answers "what may I read?". A bulk write (clear
    every shareout, delete a narrative across its rows) must not be scoped by
    that answer, or a viewer's empty-filter clear wipes the tenant — nor by the
    pinned read's subtree, or a clear pinned to a parent wipes its children.
    This is the write scope narrowed by role, read through `has_role_at_least`
    so the ladder lives in one place. A pinned `/api/w/{ws}/` request is narrowed
    too: the middleware checked membership, not role. Refused like a list is,
    for a caller in more than one tree who names no workspace."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return set()
    return {
        slug for slug in request_write_slugs(request)
        if has_role_at_least(user, slug, minimum)
    }


def workspace_slugs_for_user_id(user_id, workspace: str | None = None, *,
                                write: bool = False) -> set[str]:
    """The workspace slugs a user (by pk) may LIST within — the MCP-side
    counterpart of `request_workspace_slugs`, for tools that carry a token
    subject rather than a request. `workspace` pins one (it must be a
    membership, else empty): a read then covers the user's workspaces below it
    too (`pinned_read_scope`); with `write=True` (a bulk write, e.g. purging
    session noise) exactly that workspace (`write_scope`). Same rule unpinned:
    in more than one tree → `WorkspaceRequired`. Empty set for an unresolvable
    user, so a scoped query fails CLOSED (sees/clears nothing) instead of
    falling back to global."""
    if user_id is None:
        return set()
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None:
        return set()
    if workspace and not is_member(user, workspace):
        return set()
    return write_scope(user, workspace) if write else read_scope(user, workspace)


def effective_memberships(ws, *, include_guests: bool = False) -> list[WorkspaceMembership]:
    """Everyone who is IN `ws`, as `membership()` would answer for each of them.

    The listing counterpart of `membership`: a workspace's own rows are only half
    the answer, because an owner or admin of any ancestor is one here too. Every
    surface that listed `ws.memberships` directly — the members page, an agent's
    roster, who gets pushed, who hears a supervisor frame, the last-owner guard —
    silently left those inherited owners out, so the org's owners were invisible
    on, and unpushed by, every division they administer.

    Direct rows come back as they are (user prefetched). An ancestor owner or
    admin gets a SYNTHETIC unsaved row at that role — replacing a weaker direct
    row if they hold one,
    exactly as `membership()` answers for them. `inherited = True` marks it: there
    is nothing here to change or remove, the grant lives on the ancestor. Direct
    rows carry `inherited = False`.
    """
    slug = ws.pk if hasattr(ws, "pk") else ws
    got = effective_memberships_of([ws], include_guests=include_guests)
    if slug not in got:
        raise Workspace.DoesNotExist(f"no workspace {slug!r}")
    return got[slug]


#: What an effective-members answer is read from: the tree, its rows, and their people.
_EFFECTIVE_TABLES = request_memo.WORKSPACE_TABLES | {"auth_user"}


def effective_memberships_of(workspaces, *, include_guests: bool = False) -> dict[str, list[WorkspaceMembership]]:
    """`effective_memberships` of each of `workspaces` (Workspace rows or slugs; a slug
    that names none is left out), by slug: one read of their direct rows and one of every
    ancestor's, for all of them, not a few per workspace.

    Kept per workspace for the request (`request_memo`): a session read asks the members
    of its workspace from several legs (`audience` — its members, the agent's owners),
    and an agent's admins ask it again; each was a workspace read and two membership
    reads (prod: 8 membership and 5 workspace reads on one session detail). Each caller
    gets its own list; the rows in it are shared, so treat them as read-only."""
    out: dict[str, list[WorkspaceMembership]] = {}
    todo = []
    for w in workspaces:
        slug = w.pk if hasattr(w, "pk") else w
        kept = request_memo.lookup(("effective", slug, include_guests), tables=_EFFECTIVE_TABLES)
        if kept is request_memo.MISSING:
            todo.append(w)
        else:
            out[slug] = list(kept)
    if todo:
        for slug, rows in _read_effective_memberships(todo, include_guests=include_guests).items():
            request_memo.store(("effective", slug, include_guests), rows, tables=_EFFECTIVE_TABLES)
            out[slug] = list(rows)
    return out


def _read_effective_memberships(workspaces, *, include_guests: bool) -> dict[str, list[WorkspaceMembership]]:
    given = list(workspaces)
    wss = {w.pk: w for w in given if hasattr(w, "pk")}
    slugs = [w for w in given if not hasattr(w, "pk") and w not in wss]
    if slugs:
        wss.update(Workspace.objects.in_bulk(slugs))
    if not wss:
        return {}
    direct = (WorkspaceMembership.objects.filter(workspace_id__in=list(wss)).select_related("user")
              .order_by("joined_at"))
    if not include_guests:
        direct = direct.exclude(role=_GUEST)  # fail-safe: who is IN a workspace never counts a guest
    out: dict[str, dict] = {slug: {} for slug in wss}
    for m in direct:
        m.inherited = False
        out[m.workspace_id][m.user_id] = m
    ancestors = {slug: ws.role_ancestor_slugs() for slug, ws in wss.items()}
    every = {a for chain in ancestors.values() for a in chain}
    upstream = list(
        WorkspaceMembership.objects.filter(
            workspace_id__in=every, role__in=WorkspaceMembership.INHERITS_DOWN,
        ).select_related("user").order_by("joined_at")
    ) if every else []
    for slug, ws in wss.items():
        if not ancestors[slug]:
            continue
        rows = out[slug]
        mine_above = set(ancestors[slug])
        best: dict[int, WorkspaceMembership] = {}
        for up in upstream:
            if up.workspace_id not in mine_above:
                continue
            held = best.get(up.user_id)
            if held is None or _better(held.role, up.role) != held.role:
                best[up.user_id] = up
        for user_id, up in best.items():
            mine = rows.get(user_id)
            if mine is not None and _better(mine.role, up.role) == mine.role:
                continue  # a direct row as strong already says it, and can be acted on
            # A copy, never the direct row mutated in place: a caller that saved
            # a row it was handed would otherwise persist an inherited grant.
            synthetic = WorkspaceMembership(
                workspace=ws, user=up.user, role=up.role, joined_at=up.joined_at,
            )
            synthetic.inherited = True
            synthetic.inherited_from = up.workspace_id  # the ancestor the grant lives on
            rows[user_id] = synthetic
    return {slug: list(rows.values()) for slug, rows in out.items()}


def member_user_ids(ws) -> set[int]:
    """User ids of everyone in `ws`, inherited owners and admins included."""
    return {m.user_id for m in effective_memberships(ws)}


def owner_user_ids(ws) -> set[int]:
    """User ids of everyone who OWNS `ws`: its direct owners plus the owners of
    every ancestor. OWNER only, never SUPERUSER: this is who is TOLD things about
    the workspace (pushes, the agent feed, owner notices), and a superuser holds
    the same keys as oversight without the mail (`WorkspaceMembership.ROLE_RANK`)."""
    return {m.user_id for m in effective_memberships(ws) if m.role == WorkspaceMembership.OWNER}


def workspace_member_ids(ws) -> list[int]:
    """User ids of every member of a workspace, inherited owners included. Used
    to fan a supervisor update out to each member's live socket."""
    return sorted(member_user_ids(ws))


def user_default_workspace(user) -> Workspace | None:
    """The user's workspace when unambiguous — their sole membership, else None
    (0 or 2+ memberships). Used to resolve a default for headless PAT callers."""
    rows = list(_rows(user=user).select_related("workspace")[:2])
    return rows[0].workspace if len(rows) == 1 else None


def creation_workspace(request) -> Workspace | None:
    """The workspace a CREATE lands in — resolved only from tenants the caller
    is already in. `None` means "cannot be resolved"; the caller turns that
    into a 422.

    It never enrols the caller. A create endpoint must not do

        ws = pinned or ensure_default_workspace()
        ensure_member(ws, request.user)          # <- grants EDITOR

    On the flat mount `request.workspace_slug` is None, so `ws` would be the org
    default (`dimagi`) *regardless of who was calling*, and `ensure_member`
    would grant them EDITOR of it as a side effect of posting a shareout. An
    invite-admitted user — whose defining property is that they are NOT on the
    domain allowlist — would become an editor of `dimagi` by creating one row,
    and from there pass every editor gate on the agent fleet. There are three
    ways into a workspace and no automatic join (`docs/architecture/roles.md`).

    Resolution, both legs membership-bound:

    1. Pinned `/api/w/{ws}/…` — `WorkspaceResolveMiddleware` already gated
       membership before setting `workspace_slug`, so this needs no recheck.
    2. Otherwise the caller's SOLE workspace (direct memberships plus what they
       own by inheritance) — unambiguous, so nothing is being guessed.
    3. Otherwise `None`: they belong to nothing, or to several workspaces and
       named none. `creation_refusal` says which, for the caller's 422.

    There is no leg between 1 and 2 for "the org default, if the caller is a
    member": it would silently file a multi-workspace caller's writes in
    `dimagi`, where the reviewer of a `connect` narrative could never find it.
    Nothing on canopy lives outside a workspace, and a caller in more than one
    must say which.

    Resolving a workspace is not permission to write in it: every caller still
    checks the editor role on what this returns.
    """
    pinned = getattr(request, "workspace_slug", None)
    if pinned:
        ws = Workspace.objects.filter(slug=pinned).first()
        if ws is not None:
            return ws
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    # Bootstraps a fresh deployment: the first user owns the org default, so
    # their first write has somewhere to land. A no-op once it exists.
    ensure_default_workspace()
    slugs = user_workspace_slugs(user)
    if len(slugs) != 1:
        return None
    return Workspace.objects.filter(slug=next(iter(slugs))).first()


def creation_refusal(request) -> str:
    """Why `creation_workspace` returned None — the `detail` of the 422.

    Names the caller's workspaces when there are several, because the fix is
    to pick one, and a refusal that does not say from what is a refusal people
    work around."""
    user = getattr(request, "user", None)
    slugs = (
        sorted(user_workspace_slugs(user))
        if user is not None and getattr(user, "is_authenticated", False)
        else []
    )
    if len(slugs) > 1:
        return (
            f"you belong to {len(slugs)} workspaces ({', '.join(slugs)}); name the one "
            "this belongs in: send it to /api/w/<workspace>/… (the MCP tools take "
            "`workspace`; the canopy CLI reads CANOPY_WEB_WORKSPACE)"
        )
    return "you do not belong to a workspace that can own this; ask an owner for an invite"


def current_workspace(user, explicit: str | None = None) -> Workspace:
    """Resolve the workspace a caller is acting in.

    explicit slug (caller must be a member) -> that workspace;
    else the caller's sole membership; else ValueError (none / ambiguous).
    Single resolution point for PAT callers, MCP tools, and the flat compat shim.
    """
    if explicit:
        ws = Workspace.objects.filter(slug=explicit).first()
        if ws is None or not is_member(user, explicit):
            raise ValueError(f"workspace '{explicit}' not found or not a member")
        return ws
    ws = user_default_workspace(user)
    if ws is None:
        raise ValueError("no unambiguous workspace for user; specify one")
    return ws


# ---- members ----


class MemberError(Exception):
    """Raised by `set_member_role` / `remove_member` / `add_tree_member` for any
    reason a member mutation can't proceed.

    `.code` is a closed set (`not_found`, `last_owner`, `invalid_role`,
    `already_member` — an add for someone with a row here already) an HTTP layer maps to a status — same shape
    as `InviteError` below.
    """

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def is_last_owner(m: WorkspaceMembership) -> bool:
    """True iff `m` is an owner membership and the only owner left in its
    workspace. Shared by `remove_member` and `set_member_role` below so the
    "can't strand a workspace without an owner" guard lives in exactly one
    place. Must only be called from inside `_guarded_owner_mutation`'s
    transaction — see its docstring for why an un-locked call here is a
    TOCTOU hazard.

    An owner of an ANCESTOR counts: the workspace is not stranded while someone
    up the tree still owns it, so a direct owner may step down beside them.
    Counting only the direct rows refused exactly that — a division created by
    someone the org's owners already administer could never be handed back."""
    if m.role != WorkspaceMembership.OWNER:
        return False
    direct = WorkspaceMembership.objects.filter(
        workspace_id=m.workspace_id, role=WorkspaceMembership.OWNER
    ).count()
    if direct > 1:
        return False
    ancestors = m.workspace.role_ancestor_slugs()
    return not (
        ancestors
        and WorkspaceMembership.objects.filter(
            workspace_id__in=ancestors, role=WorkspaceMembership.OWNER,
        ).exists()
    )


def _guarded_owner_mutation(*, workspace: Workspace, user_id, mutate):
    """The single choke point for any mutation that can remove a workspace's
    last owner (a role change OR a removal) — both `set_member_role` and
    `remove_member` go through this so the "never zero owners" guard has
    exactly one transaction + lock boundary instead of two independent
    check-then-act windows.

    TOCTOU this closes: workspace with owners A and B. A demotes/removes B
    while B (in a truly concurrent request) demotes/removes A. Un-guarded,
    both read count(owner)==2, both pass `is_last_owner`, both commit — zero
    owners, workspace permanently unmanageable via the API. Locking every
    currently-OWNER row of the workspace (`select_for_update`) BEFORE
    fetching the target row means the second transaction blocks on the
    first's commit; Postgres then re-evaluates the WHERE clause against the
    post-commit row versions (EvalPlanQual), so by the time it proceeds the
    now-demoted-from-owner row no longer matches `role=OWNER` and the count
    correctly reads 1 — the second mutation is correctly rejected instead of
    both racing through. (sqlite — this repo's test DB — has no row locking;
    `has_select_for_update` is False so Django silently drops the FOR UPDATE
    clause. See test_member_roles.py's TOCTOU tests for what can and can't be
    proven against that backend.)

    `mutate(m)` does the actual role-change/delete once the target row (and,
    if it's currently an owner, the lock) is in hand; it may raise
    `MemberError('last_owner')` itself via `is_last_owner`.
    """
    with transaction.atomic():
        # Lock every currently-OWNER row of this workspace first, before even
        # fetching the target — this is what makes a concurrent mutation on a
        # DIFFERENT owner of the same workspace serialize against this one.
        list(
            WorkspaceMembership.objects.select_for_update().filter(
                workspace_id=workspace.pk, role=WorkspaceMembership.OWNER
            )
        )
        try:
            m = WorkspaceMembership.objects.select_related("user").get(
                workspace=workspace, user_id=user_id
            )
        except WorkspaceMembership.DoesNotExist:
            raise MemberError("not_found")
        return mutate(m)


def set_member_role(*, workspace: Workspace, user_id, role: str, by=None) -> WorkspaceMembership:
    """Change a member's role. Idempotent: setting the role a member already
    holds succeeds as a no-op (and, deliberately, never trips the last-owner
    guard — see `test_set_member_role_is_idempotent`). Raises
    `MemberError('invalid_role')` if `role` isn't one `ROLE_RANK` knows (a
    caller that bypassed the HTTP schema's `Literal`, e.g. a shell/MCP call —
    `.save()` doesn't enforce Django `choices`, and an unranked role would
    later KeyError inside `accept_invite`), `MemberError('not_found')` if
    `user_id` isn't a member of `workspace`, or `MemberError('last_owner')`
    if this would demote the workspace's only remaining owner. See
    `_guarded_owner_mutation` for the transaction/lock this runs inside.

    A demotion within this workspace needs no sweep of its own: every grant
    that hangs off being here re-reads the role when it is used (an agent
    admin is checked against membership, editor gates against the role), and
    the person is still in the tenant. What a demotion CAN do is take an owner
    or admin out of the workspaces below this one, which they only reached by
    inheritance — so those are swept exactly as a removal would sweep them
    (`departure.sweep`, which touches only workspaces they are no longer in).
    """
    # A guest is made by a guest invite, which carries the scope; a role change never makes one.
    if role not in WorkspaceMembership.ROLE_RANK or role == _GUEST:
        raise MemberError("invalid_role")

    def _mutate(m: WorkspaceMembership) -> WorkspaceMembership:
        if role != m.role:
            if is_last_owner(m):
                raise MemberError("last_owner")
            carried_down = m.role in WorkspaceMembership.INHERITS_DOWN
            m.role = role
            m.scope = {}  # a full member has no scope; promoting a guest drops theirs
            m.save(update_fields=["role", "scope"])
            if carried_down:
                from . import departure

                departure.sweep(m.user, workspace.slug, by=by)
        return m

    return _guarded_owner_mutation(workspace=workspace, user_id=user_id, mutate=_mutate)


def remove_member(*, workspace: Workspace, user_id, by=None) -> None:
    """Remove a member. Raises `MemberError('not_found')` if `user_id` isn't
    a member of `workspace`, or `MemberError('last_owner')` if this would
    remove the workspace's only remaining owner. See `_guarded_owner_mutation`
    for the transaction/lock this runs inside — moved here (out of the API
    view) so it shares that boundary with `set_member_role` instead of each
    route running its own independent, unlocked check-then-act.

    Also revokes everything the membership carried (`departure.sweep`): agent
    and runner admin grants, chat participation, lent GitHub tokens, agent
    ownership, their box on this tenant's agents — and closes their live chat
    sockets here. In the same transaction, so a removal never half-happens.
    """

    def _mutate(m: WorkspaceMembership) -> None:
        if is_last_owner(m):
            raise MemberError("last_owner")
        m.delete()
        from . import departure

        departure.sweep(m.user, workspace.slug, by=by)
        from . import teams  # noqa: PLC0415 — teams reads this module

        teams.leave_with_organisation(m.user, tree_roots({workspace.slug})[workspace.slug], by=by)

    _guarded_owner_mutation(workspace=workspace, user_id=user_id, mutate=_mutate)


def set_app_member_app(*, workspace: Workspace, user_id, app_key: str, app_roles: list[str] | None,
                       by=None) -> WorkspaceMembership | None:
    """Change what an APP MEMBER (a guest) holds in ONE app: `app_roles` puts them in `app_key` at
    exactly those app roles (adding the app, or replacing the roles they had in it); None takes them out of it. Their other
    apps are untouched. Taking them out of their last app removes them from the workspace
    (`remove_member`, with its sweep) and returns None: an app member in for nothing is no one.

    What they reach in an app is read live from this scope (`guest_app_roles`, the session
    tenant leg, `app_role` access lines), so the change holds at once with nothing to sweep.
    Whether each is one the app declares and `by` may maintain the app is the caller's
    (`guests.validate_scope`). `MemberError('not_found')` if they are not here at all,
    `MemberError('invalid_role')` if they are a full member: a role, not a scope, says what
    they reach."""
    with transaction.atomic():
        m = (WorkspaceMembership.objects.select_for_update()  # authz-exempt: the TARGET's row
             .filter(workspace=workspace, user_id=user_id).first())
        if m is None:
            raise MemberError("not_found")
        if m.role != _GUEST:
            raise MemberError("invalid_role")
        apps = dict((m.scope or {}).get("apps") or {})
        if app_roles is None:
            apps.pop(app_key, None)
        else:
            apps[app_key] = guests.stored_roles(app_roles)
        if not apps:
            remove_member(workspace=workspace, user_id=user_id, by=by)
            return None
        m.scope = {**(m.scope or {}), "apps": apps}
        m.save(update_fields=["scope"])
        return m


def forget_app(*, workspace: Workspace, app_key: str, by=None) -> dict:
    """An app of `workspace` is going away: take it out of every app member's scope and every
    outstanding app-member invite, so an app later installed under the same key opens to nobody
    who was in the old one. An app member left with no app is removed (`remove_member`, its
    sweep); an invite left with no app is revoked. Returns counts, for the caller's record."""
    counts = {"narrowed": 0, "removed": 0, "invites_narrowed": 0, "invites_revoked": 0}
    with transaction.atomic():
        rows = (WorkspaceMembership.objects.select_for_update()  # authz-exempt: every app member of the workspace
                .filter(workspace=workspace, role=_GUEST, scope__apps__has_key=app_key))
        for m in rows:
            if set((m.scope or {}).get("apps") or {}) == {app_key}:
                remove_member(workspace=workspace, user_id=m.user_id, by=by)
                counts["removed"] += 1
            else:
                set_app_member_app(workspace=workspace, user_id=m.user_id, app_key=app_key, app_roles=None, by=by)
                counts["narrowed"] += 1
        for inv in WorkspaceInvite.objects.select_for_update().filter(
                workspace=workspace, role=_GUEST, accepted_at__isnull=True, revoked_at__isnull=True,
                scope__apps__has_key=app_key):
            apps = {k: v for k, v in ((inv.scope or {}).get("apps") or {}).items() if k != app_key}
            if apps:
                inv.scope = {**inv.scope, "apps": apps}
                inv.save(update_fields=["scope"])
                counts["invites_narrowed"] += 1
            else:
                inv.revoked_at = timezone.now()  # the row is locked and outstanding: `invites.revoke_invite`'s rule
                inv.save(update_fields=["revoked_at"])
                counts["invites_revoked"] += 1
    return counts


def add_tree_member(*, workspace: Workspace, user_id, role: str, visible: set[str], by=None) -> WorkspaceMembership:
    """Add someone who is ALREADY in `workspace`'s tree to it directly, at `role`
    — the fix for a gap the member tree shows (an editor of the org who is not
    in one of its divisions), without an email invite.

    Only a person the caller can already see in the same tree may be added:
    they must be a member (directly or by inheritance) of some workspace in
    `visible` (the caller's own workspaces) that shares `workspace`'s root.
    Anyone else is `MemberError('not_found')` — this is never a way to add an
    arbitrary user id. `MemberError('already_member')` if they hold a direct
    row here already (a role change is `set_member_role`);
    `MemberError('invalid_role')` for a role `ROLE_RANK` does not know.

    The authority check (who may grant `role`) is the caller's, made before
    this is called; the row itself is created by `_grant`, the shared path."""
    if role not in WorkspaceMembership.ROLE_RANK or role == _GUEST:
        raise MemberError("invalid_role")
    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None:
        raise MemberError("not_found")
    root = tree_roots({workspace.slug})[workspace.slug]
    theirs = user_workspace_slugs(user) & set(visible)
    # An agent's own login always belongs where its agent lives.
    home = getattr(getattr(user, "agent_identity", None), "workspace_id", None)
    if home != workspace.slug and (not theirs or root not in set(tree_roots(theirs).values())):
        raise MemberError("not_found")
    # authz-exempt: is the TARGET already here
    if WorkspaceMembership.objects.filter(workspace=workspace, user=user).exists():  # authz-exempt
        raise MemberError("already_member")
    return _grant(workspace, user, role, invited_by=by)


# ---- the membership-creating path shared by invites and access requests ----


def _grant(ws: Workspace, user, role: str, invited_by=None, *, scope: dict | None = None) -> WorkspaceMembership:
    """Create the membership, or raise an existing one to `role`. Upgrade-only,
    exactly like `accept_invite`: a grant never demotes anyone.

    A GUEST grant needs its `scope` (validated by the caller, `guests.validate_scope`): a new
    guest gets exactly it; an existing guest's app roles are merged with it (each app at the
    new grant's role); a full member is left as they are — they already reach more."""
    if role == _GUEST and not (scope or {}).get("apps"):
        raise MemberError("invalid_role")
    m, created = WorkspaceMembership.objects.get_or_create(
        workspace=ws, user=user,
        defaults={"role": role, "invited_by": invited_by, "scope": scope if role == _GUEST else {}},
    )
    if created:
        return m
    if role == _GUEST:
        if m.role == _GUEST:
            m.scope = {"apps": {**((m.scope or {}).get("apps") or {}), **scope["apps"]}}
            m.save(update_fields=["scope"])
        return m
    if WorkspaceMembership.ROLE_RANK[role] > WorkspaceMembership.ROLE_RANK[m.role]:
        m.role = role
        m.scope = {}
        m.save(update_fields=["role", "scope"])
    return m


def mail_recipients(users, ws) -> list:
    """`users` minus the SUPERUSERS of `ws` (direct or inherited): a role's
    fan-out — a blocking alert to everyone who could close it, an access request
    to everyone who could approve it — reaches the owners and admins, never the
    superusers, whose role is oversight. Unless that leaves nobody: then all of
    `users`, so a fan-out may thin out but never reach no one."""
    users = list(users)
    quiet = {m.user_id for m in effective_memberships(ws) if m.role == WorkspaceMembership.SUPERUSER}
    kept = [u for u in users if u.pk not in quiet]
    return kept or users


def held_slugs() -> set[str]:
    """Every workspace on hold (`Workspace.held`) and every workspace below one:
    what the claim refuses turns in. Empty — and one query — when nothing is held."""
    held = set(Workspace.objects.filter(held=True).values_list("slug", flat=True))
    if not held:
        return set()
    return held.union(*descendant_map(held, teams=True).values())


def held_by(slug: str) -> Workspace | None:
    """The workspace whose hold covers `slug` — itself or its nearest held
    ancestor — or None."""
    ws = Workspace.objects.filter(slug=slug).first()
    if ws is None:
        return None
    if ws.held:
        return ws
    ancestors = ws.ancestor_slugs()
    held = {w.slug: w for w in Workspace.objects.filter(slug__in=ancestors, held=True)}
    return next((held[a] for a in ancestors if a in held), None)
