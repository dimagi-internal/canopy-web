"""Alert source `app_release_failing`: an app's new version made one of its pages stop with an error.

One alert per version, raised once `page_health.watch` has marked it (`AppVersion.failing_at`: its docstring has the
rule), and gone when another version goes live, the app is switched off, or `STANDS` has passed. WHO HAS IT:

* the person who maintains the app (the `maintainer` role), the one who has had it longest; other people who maintain
  it are told once too;
* the agent that maintains it, when no person does;
* nobody by name when it has no maintainer: the workspace's admins are each told once.

It names the app and its pages, and says how many openings failed; never who opened them or what the error said.
"""
from __future__ import annotations

import datetime as dt

from apps.attention.alerts import DISMISS, Action, Inform, Raise
from apps.harness.initiator import _agent_login_of
from apps.workspaces import permissions as perms
from apps.workspaces.access_requests import access_request_recipients
from apps.workspaces.services import mail_recipients

from . import access, page_health
from .models import AppInstallation, AppRoleGrant

KIND = "app_release_failing"
SEVERITY = "action"
HANDLER = "source"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)

STANDS = dt.timedelta(days=30)


def _url(inst: AppInstallation) -> str:
    return f"/w/{inst.workspace_id}/apps/{inst.key}/customize"


def _keepers(inst: AppInstallation) -> tuple[list, object]:
    """(the people who maintain the app, longest first; the agent that does, if no person does)."""
    people, agent = [], None
    for g in (AppRoleGrant.objects.filter(installation=inst, role=access.MAINTAINER, user__is_active=True)
              .select_related("user").order_by("granted_at", "pk")):
        if not perms.can(g.user, inst.workspace_id, perms.READ):
            continue
        of = _agent_login_of(g.user)
        if of is None:
            people.append(g.user)
        else:
            agent = agent or of
    return people, None if people else agent


def _admins(inst: AppInstallation) -> list:
    return [u for u in mail_recipients(access_request_recipients(inst.workspace), inst.workspace)
            if access.may_manage(u, inst.workspace_id) and _agent_login_of(u) is None]


def _raise(inst: AppInstallation) -> Raise:
    v = inst.live
    titles = {p["slug"]: p["title"] for p in inst.manifest.get("pages", [])}
    pages = page_health.failing(inst) or page_health.stopped(inst)
    named = " and ".join(f"“{titles.get(p, p)}”" for p in pages[:3]) or "a page"
    title = f"“{inst.name}” has a page that stops with an error since its last update"
    body = (f"Since version {v.number} went live, {named} often stops with an error when opened. The app's "
            "settings show where. Fix it, or make the earlier version live again there.")
    people, agent = _keepers(inst)
    told = people[1:] if people else [] if agent else _admins(inst)
    return Raise(
        subject_key=f"app-version:{v.pk}", workspace=inst.workspace_id, title=title, body=body,
        details=f"App {inst.key}, version {v.number}, pages: {', '.join(pages) or 'see its settings'}. "
                "Counts by error type and line: get_workspace_app_page_health.",
        url=_url(inst), scopes=(f"workspace:{inst.workspace_id}",), fingerprint=str(v.number),
        handler_user=people[0].pk if people else None, handler_agent=agent.pk if agent else None,
        ask="Fix the page, or make the earlier version live again." if people else "",
        inform=tuple(Inform(user=u.pk, key="failing", title=title, body=body, url=_url(inst), quiet=True) for u in told))


def reconcile(now) -> list[Raise]:
    page_health.watch(now)
    return [_raise(inst) for inst in AppInstallation.objects.filter(enabled=True, live__failing_at__gte=now - STANDS)
            .select_related("live", "workspace")]


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    inst = AppInstallation.objects.filter(workspace_id=alert.workspace_id,
                                          versions__pk=alert.subject_key.partition(":")[2]).first()
    if inst is None or not access.may_maintain(user, inst):
        return []
    return [Action("open", "See where it fails", closes=False, href=alert.url), DISMISS]


def perform(alert, user, action_id) -> None:
    raise ValueError(f"app_release_failing has no handler for {action_id!r}")
