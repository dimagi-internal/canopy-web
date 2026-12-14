"""Workspace apps in a person's account menu: which apps they may put there, which they did (`AppMenuPin`), and
what each entry offers. The menu itself is one feed, `local_apps.api.list_local_app_menu`, which also carries
the items local apps add; this module answers only for workspace apps.

An app's entry opens the app; when the person can open more than one of its pages, those pages are its
sub-menu, in the app's own order (its `nav` member pages they hold the role for)."""
from __future__ import annotations

from apps.workspaces import permissions as perms

from . import access
from .models import AppInstallation, AppMenuPin


def _readable(user, workspace_ids: set[str]) -> set[str]:
    return perms.slugs_with(user, perms.READ, within=workspace_ids)


def may_open(user, inst: AppInstallation) -> bool:
    """An enabled app in a workspace `user` reads, or one a guest scope of theirs names."""
    return inst.enabled and (bool(_readable(user, {inst.workspace_id})) or access.is_guest_of(user, inst))


def openable(user) -> list[AppInstallation]:
    """Every app `user` may put in their menu, across all their workspaces, by workspace then name."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as access.py

    readable = perms.slugs_with(user, perms.READ)
    rows = list(AppInstallation.objects.filter(enabled=True, workspace_id__in=readable).select_related("workspace"))
    have = {r.pk for r in rows}
    for slug, scope in wsvc.guest_scopes(user).items():
        keys = list(scope.get("apps") or {})
        if keys:
            rows += [i for i in AppInstallation.objects.filter(enabled=True, workspace_id=slug, key__in=keys)
                     .select_related("workspace") if i.pk not in have and access.is_guest_of(user, i)]
    return sorted(rows, key=lambda i: ((i.workspace.display_name or i.workspace_id).lower(), i.name.lower()))


def pinned(user) -> list[AppInstallation]:
    """`user`'s pinned apps they can still open, in the order they added them. A pin they can no longer open stays
    stored (it comes back with their access) and is not listed."""
    pins = list(AppMenuPin.objects.filter(user=user, installation__enabled=True)
                .select_related("installation__workspace"))
    readable = _readable(user, {p.installation.workspace_id for p in pins})
    return [p.installation for p in pins
            if p.installation.workspace_id in readable or access.is_guest_of(user, p.installation)]


def pin(user, inst: AppInstallation) -> None:
    AppMenuPin.objects.get_or_create(user=user, installation=inst)


def unpin(user, inst: AppInstallation) -> None:
    AppMenuPin.objects.filter(user=user, installation=inst).delete()


def entry(user, inst: AppInstallation) -> dict:
    """The app's menu entry: its name, where it opens, and the pages `user` may open as its sub-menu (only when
    there is more than one: a one-page app is a single link)."""
    base = f"/w/{inst.workspace_id}/apps/{inst.key}"
    roles = access.roles_for(user, inst)
    pages = [p for p in inst.manifest.get("pages", [])
             if p.get("audience") == "member" and p.get("nav", True) and p.get("role") in roles]
    links = [{"label": p.get("title") or p["slug"], "path": f"{base}/{p['slug']}"} for p in pages]
    return {"label": inst.name, "path": base, "links": links if len(links) > 1 else [],
            "workspace": inst.workspace_id, "workspace_name": inst.workspace.display_name or inst.workspace_id}
