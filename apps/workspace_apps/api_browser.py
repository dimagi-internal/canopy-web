"""The browser extension's question: which of my apps have a page for this tab?

`GET /api/browser/apps?url=<tab url>` → every installed, enabled app the caller can
use, across their workspaces, with a `browser` entry matching the URL
(`browser.entries_for`). An entry is listed only when the caller holds the page's
role (`access.roles_for`), the same test that decides whether `get_workspace_app`
shows them that page, so the panel lists nothing it could not draw. A guest is asked
only about the apps their scope names.

`GET /api/browser/home` → the same apps, whatever the tab: the panel's list of apps,
shown when nothing matches the tab or when the person asks for it. Each carries its
home pages (opened with no tab access) and the sites its tab pages open beside.
Design: docs/architecture/browser-extension.md.
"""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.connections import declarations
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import access, browser
from .models import AppInstallation
from .schemas import BrowserAppOut, BrowserHomeAppOut, BrowserHomePageOut

router = Router(auth=session_auth, tags=["workspace-apps"])


def _rows(user, installations, url: str) -> list[dict]:
    rows = []
    for inst in installations:
        entries = browser.entries_for(inst.manifest, url)
        if not entries:
            continue
        # Read only for an app that has a page for this tab: a handful, never every app.
        roles = access.roles_for(user, inst)
        rows.extend({"inst": inst, **e} for e in entries if e["role"] in roles)
    return rows


def _each_installation(request: HttpRequest, rows_for) -> list[dict]:
    """`rows_for(user, installations)` over every enabled app with a `browser` key in the
    caller's workspaces (each organisation once), then a guest's own apps, deduplicated."""
    user = request.user
    with_browser = (AppInstallation.objects.filter(enabled=True, manifest__has_key="browser")
                    .select_related("workspace"))

    def read():
        return rows_for(user, with_browser.filter(workspace_id__in=wsvc.request_workspace_slugs(request)))

    rows = wsvc.each_organisation(request, read)
    # A guest's apps: only the workspaces they are a guest of, only the apps their scope names.
    for slug, scope in wsvc.guest_scopes(user).items():
        keys = list((scope.get("apps") or {}))
        if keys:
            rows.extend(rows_for(user, with_browser.filter(workspace_id=slug, key__in=keys)))
    seen, out = set(), []
    for r in rows:
        inst = r["inst"]
        ident = (inst.workspace_id, inst.key, r.get("page"))
        if ident in seen:  # an organisation's run can overlap another's subtree
            continue
        seen.add(ident)
        out.append(r)
    return out


def _ws_name(inst) -> str:
    ws: Workspace = inst.workspace
    return ws.display_name or inst.workspace_id


@router.get("/apps", response=list[BrowserAppOut], summary="Your apps with a page for a browser tab")
@gate("member", "app-guest")
def list_browser_apps(request: HttpRequest, url: str) -> list[BrowserAppOut]:
    """The installed, enabled apps you can use, in every workspace you are in, whose pages
    declare (manifest `browser`) that they run beside a tab at `url`. An unusable or
    non-https URL matches nothing."""
    if len(url) > browser.MAX_URL:
        return []
    out = []
    for r in _each_installation(request, lambda user, insts: _rows(user, insts, url)):
        inst = r["inst"]
        out.append(BrowserAppOut(workspace=inst.workspace_id, workspace_name=_ws_name(inst),
                                 app_key=inst.key, app_name=inst.name, page_slug=r["page"],
                                 page_title=r["page_title"], adapter=r["adapter"],
                                 capabilities=r["capabilities"], acts=r["acts"], events=r["events"], matches=r["matches"]))
    out.sort(key=lambda b: (b.workspace_name.lower(), b.app_name.lower(), b.page_slug))
    return out


def _home_rows(user, installations) -> list[dict]:
    rows = []
    for inst in installations:
        homes, tabs = browser.home_pages(inst.manifest), browser.tab_pages(inst.manifest)
        if not homes and not tabs:
            continue
        roles = access.roles_for(user, inst)
        pages = [h for h in homes if h["role"] in roles]
        hosts = list(dict.fromkeys(h for t in tabs if t["role"] in roles for h in t["hosts"]))
        if pages or hosts:
            rows.append({"inst": inst, "pages": pages, "hosts": hosts})
    return rows


@router.get("/home", response=list[BrowserHomeAppOut], summary="Your apps the browser extension's panel can show")
@gate("member", "app-guest")
def list_browser_home(request: HttpRequest) -> list[BrowserHomeAppOut]:
    """The installed, enabled apps you can use, in every workspace you are in, that have a page
    for the browser extension's panel: a home page it opens from its list (no tab access),
    or a page that opens beside a tab on the sites listed."""
    out = []
    for r in _each_installation(request, _home_rows):
        inst = r["inst"]
        out.append(BrowserHomeAppOut(
            workspace=inst.workspace_id, workspace_name=_ws_name(inst), app_key=inst.key, app_name=inst.name,
            pages=[BrowserHomePageOut(slug=p["page"], title=p["page_title"]) for p in r["pages"]],
            tab_hosts=r["hosts"], providers=declarations.providers_for(inst.manifest.get("connections") or [])))
    out.sort(key=lambda b: (b.workspace_name.lower(), b.app_name.lower()))
    return out
