"""Who holds which of an app's roles — built on the workspace permission table.

An app never invents its own notion of trust. Each of its roles is a WORKSPACE
capability (`apps/workspaces/permissions.py`) asked through `perms.can`, plus
any explicit `AppRoleGrant` (to a person, or to a team for each of its people),
and only a workspace member can hold one. So
nesting, inheritance and every later change to what a workspace role means
reach every app with no edit here, and `tests/test_roles_named_only_in_workspaces.py`
still holds: nothing in this module names a workspace role.

Three tiers act on the app itself, beside its own roles:

* MANAGE (`integrations`, an admin): install, switch on/off, make public, remove,
  and publish a change that alters what the public sees or who can do what.
* MAINTAIN (managers, or anyone granted the app's `maintainer` role — the head
  of HR for Hiring, or an agent's own login): open a draft, change it, test it,
  publish new versions, roll back. Not a workspace role: running the hiring app
  is not running the workspace. The grant carries a LEVEL an admin chose
  (`AppRoleGrant.level`): `content` publishes only versions that change nothing
  about who can see or do what (`template_diff.changes` is empty); `permissions`
  may also publish ones that do — the admin approved widening this one app ahead
  of time. `may_widen` is that question; `authority` names which right a publish
  went live under, for the version's record.
* GRANT (`members.manage`): give or take app roles by name.

A GUEST of the workspace (`WorkspaceMembership.GUEST`, docs/architecture/access.md § App members)
is no member: `perms.can` answers no for them on every permission. `roles_for` opts in for them
alone, and gives a guest exactly the app roles their scope names for THIS app, beside `public`
— never `member`, never a capability role, never a grant, and nothing in any other app.
`validate_guest_apps` is what a guest scope may name, registered with `workspaces.guests`.
"""
from __future__ import annotations

from django.db.models import Q

from apps.workspaces import guests
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from .models import AppInstallation, AppRoleGrant

#: The grant-only role that maintains an app, present in every app.
MAINTAINER = "maintainer"
#: App roles nobody is given by name, by an app member's scope or an agent's `app_role` access line:
#: `public` is everyone, `member` is the whole workspace, `maintainer` runs the app.
NOT_FOR_LINES = frozenset({MAINTAINER, "member", "public"})


def roles_for(user, installation: AppInstallation, manifest: dict | None = None) -> set[str]:
    """Every role `user` holds in `installation`. Always contains `public`;
    `member` and every other role need membership of the app's workspace."""
    held = {"public"}
    ws = installation.workspace_id
    if not perms.can(user, ws, perms.READ):
        return held | guest_roles_for(user, installation, manifest)
    held.add("member")
    for name, spec in ((manifest or installation.manifest).get("roles") or {}).items():
        cap = spec.get("capability")
        if cap and perms.can(user, ws, cap):
            held.add(name)
    held |= granted_roles(user, installation)
    return held


def granted_roles(user, installation: AppInstallation) -> set[str]:
    """The roles given to `user` by name, or to a team they are in (each person of a team holds its grant; the
    caller has already asked that they are a member of the app's workspace)."""
    rows = list(AppRoleGrant.objects.filter(installation=installation)
                .filter(Q(user=user) | Q(team__isnull=False)).values_list("role", "team_id"))
    if any(team for _, team in rows):
        mine = wsvc.user_workspace_slugs(user)
        return {role for role, team in rows if team is None or team in mine}
    return {role for role, _ in rows}


def may_open(user, installation: AppInstallation) -> bool:
    """THE rule for "may this person open this app": it is switched on, and its workspace is one they read or a
    guest scope of theirs names it. Every place that opens or lists an app for a person asks this (or `openable`,
    its list form); a manager reaching a switched-off app to switch it back on is the app page's own exception."""
    return installation.enabled and (perms.can(user, installation.workspace_id, perms.READ)
                                     or is_guest_of(user, installation))


def openable(user, installations=None, *, within: set[str] | None = None, guests: bool = True) -> list[AppInstallation]:
    """`may_open` over many: of `installations` (a queryset, default every app), the ones `user` may open, each
    once, by workspace then name. `within` narrows the workspaces they READ to those; `guests` adds the apps their
    guest scopes name. A user-level view reads its members' apps once per organisation (`wsvc.each_organisation`,
    `within` = the request's, `guests=False`) and a guest's apps once beside it (`within=set()`): a guest scope is no
    organisation of theirs, so `each_organisation` never reaches it (`openable_across`)."""
    qs = (installations if installations is not None else AppInstallation.objects.all()) \
        .filter(enabled=True).select_related("workspace")
    rows = list(qs.filter(workspace_id__in=perms.slugs_with(user, perms.READ, within=within)))
    have = {r.pk for r in rows}
    for slug, scope in (wsvc.guest_scopes(user).items() if guests else ()):
        keys = list(scope.get("apps") or {})
        if keys:
            rows += [i for i in qs.filter(workspace_id=slug, key__in=keys)
                     if i.pk not in have and is_guest_of(user, i)]
    return sorted(rows, key=lambda i: ((i.workspace.display_name or i.workspace_id).lower(), i.name.lower(), i.pk))


def openable_across(request, installations=None) -> list[AppInstallation]:
    """`openable` for a user-level view (`/api/…/me`-like, no workspace in the path): the caller's apps in every
    organisation they are in, one organisation at a time, then the apps their guest scopes name; each once."""
    user = request.user
    rows = wsvc.each_organisation(request, lambda: openable(
        user, installations, within=set(wsvc.request_workspace_slugs(request)), guests=False))
    rows += openable(user, installations, within=set())
    seen: set[int] = set()
    out = [i for i in rows if not (i.pk in seen or seen.add(i.pk))]
    return sorted(out, key=lambda i: ((i.workspace.display_name or i.workspace_id).lower(), i.name.lower(), i.pk))


def visible_pages(manifest: dict, roles: set[str], *, public: bool = True) -> list[dict]:
    """The pages a holder of `roles` sees, in the manifest's order: its member pages they hold the role for, and
    (unless `public` is False) its public pages. The app page and the account menu both draw from this."""
    return [p for p in manifest.get("pages", [])
            if (p.get("audience") == "member" and p.get("role") in roles)
            or (public and p.get("audience") == "public")]


def may_manage(user, workspace) -> bool:
    """Install, switch on/off, make public, remove, approve a risky change."""
    return perms.can(user, workspace, perms.INTEGRATIONS)


def may_maintain(user, installation: AppInstallation) -> bool:
    """Draft, test, publish ordinary changes and roll back this app."""
    if may_manage(user, installation.workspace_id):
        return True
    return (perms.can(user, installation.workspace_id, perms.READ)
            and AppRoleGrant.objects.filter(installation=installation, user=user, role=MAINTAINER).exists())


def _maintainer_grant(user, installation: AppInstallation) -> AppRoleGrant | None:
    if getattr(user, "pk", None) is None or not perms.can(user, installation.workspace_id, perms.READ):
        return None
    return AppRoleGrant.objects.filter(installation=installation, user=user, role=MAINTAINER).first()


def may_widen(user, installation: AppInstallation) -> bool:
    """Publish a version that changes who can see or do what in this app (its connections,
    browser declaration, roles, readers, public surfaces): an admin, or a maintainer an
    admin granted the `permissions` level."""
    if may_manage(user, installation.workspace_id):
        return True
    g = _maintainer_grant(user, installation)
    return g is not None and g.level == AppRoleGrant.PERMISSIONS


def authority(user, installation: AppInstallation) -> str:
    """Which right `user` publishes this app under: `admin`, `maintainer:<level>`, or ''."""
    if may_manage(user, installation.workspace_id):
        return "admin"
    g = _maintainer_grant(user, installation)
    return f"{MAINTAINER}:{g.level}" if g else ""


def is_helper(user, draft) -> bool:
    """Is `user` an agent a maintainer asked to work on this open draft? Still
    only while it is a member of the workspace and the draft is open."""
    return (getattr(user, "pk", None) is not None and draft.status == draft.DRAFT
            and perms.can(user, draft.installation.workspace_id, perms.READ)
            and draft.helpers.filter(pk=user.pk).exists())


def may_help(agent_user, workspace) -> bool:
    """May this agent login be asked to work on an app's draft here? Only an
    agent's own login (never a person's), and only a member of the workspace."""
    return (agent_user is not None and hasattr(agent_user, "agent_identity")
            and perms.can(agent_user, workspace, perms.READ))


def may_grant(user, workspace) -> bool:
    """Give or take an app role by name: the tier that already manages members."""
    return perms.can(user, workspace, perms.MEMBERS_MANAGE)


def guest_roles_for(user, installation: AppInstallation, manifest: dict | None = None) -> set[str]:
    """The app roles a GUEST of the app's workspace holds in this app: the ones their scope names, each
    only while the app still declares it. A member is never a guest."""
    if not getattr(user, "is_authenticated", False):
        return set()
    return (set(wsvc.guest_app_roles(user, installation.workspace_id, installation.key))
            & set((manifest or installation.manifest).get("roles") or {}))


def is_guest_of(user, installation: AppInstallation) -> bool:
    """Does `user` reach this app ONLY as a guest of its workspace, with a role in it?"""
    return bool(guest_roles_for(user, installation))


def app_member_roles(manifest: dict) -> list[str]:
    """The app roles an app member may hold in an app with this manifest: every role it declares
    but the ones nobody is given by name (`NOT_FOR_LINES`). What `validate_guest_apps` accepts."""
    return sorted(r for r in (manifest.get("roles") or {}) if r not in NOT_FOR_LINES)


def validate_guest_apps(workspace: str, entries: dict, by) -> dict:
    """What a guest scope's `apps` may name (`workspaces.guests.validate_scope`): each an app
    installed here, at one or more roles its manifest declares (never `maintainer`, `member` or
    `public`), and given by someone who may maintain that app."""
    out: dict[str, str | list[str]] = {}
    for key, asked in entries.items():
        inst = AppInstallation.objects.filter(workspace_id=workspace, key=key).first()
        if inst is None:
            raise guests.ScopeError(f"no app {key!r} in {workspace!r}")
        declared = inst.manifest.get("roles") or {}
        roles = guests.app_roles(asked)
        bad = [r for r in (asked if isinstance(asked, list) else [asked]) if r not in app_member_roles(inst.manifest)]
        if bad or not roles:
            raise guests.ScopeError(f"app {key!r} has no role {(bad or [asked])[0]!r} an app member can hold "
                                    f"(it declares: {', '.join(sorted(declared)) or 'none'})")
        if by is None or not may_maintain(by, inst):
            raise guests.ScopeError(f"making someone an app member of {key!r} needs the right to maintain it", status=403)
        out[key] = guests.stored_roles(roles)
    return out


def describe_guest_apps(workspace: str, entries: dict) -> list[str]:
    """"Household (assistant)" for each app a guest scope names."""
    names = dict(AppInstallation.objects.filter(workspace_id=workspace, key__in=list(entries))
                 .values_list("key", "name"))
    return [f"{names.get(key, key)} ({', '.join(guests.app_roles(value))})" for key, value in entries.items()]
