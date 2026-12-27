"""What canopy tells an app's people about its email: that it paused itself, and once a day what is held.

Counts and reasons only: no address, no subject and no text is in either.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter

from django.conf import settings
from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.html import escape

from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.notifications import _button, _send

from ..access import MAINTAINER
from ..models import AppEmail, AppInstallation, AppRoleGrant
from . import control

SUMMARY_EVERY = dt.timedelta(hours=20)


def screen_url(inst: AppInstallation) -> str:
    return f"{settings.CANOPY_PUBLIC_BASE_URL.rstrip('/')}/w/{inst.workspace_id}/apps/{inst.key}/customize/email"


def keepers(inst: AppInstallation) -> list[User]:
    """The app's maintainers, else the workspace's admins; people only."""
    def people(users):
        return [u for u in users if u.is_active and u.email and not hasattr(u, "agent_identity")]

    named = people(User.objects.filter(pk__in=AppRoleGrant.objects.filter(
        installation=inst, role=MAINTAINER, user__isnull=False).values("user")))
    return [u for u in named if perms.can(u, inst.workspace_id, perms.READ)] or admins(inst)


def admins(inst: AppInstallation) -> list[User]:
    held = [m.user for m in wsvc.effective_memberships(inst.workspace) if not hasattr(m.user, "agent_identity")]
    held = [u for u in held if u.is_active and u.email and perms.can(u, inst.workspace_id, perms.INTEGRATIONS)]
    return wsvc.mail_recipients(held, inst.workspace)


def _tell(users, subject: str, line: str, inst: AppInstallation) -> int:
    url = screen_url(inst)
    n = 0
    for u in {u.pk: u for u in users}.values():
        n += _send(subject, f"{line}\n\nSee it here: {url}\n",
                   f"<p>{escape(line)}</p>{_button(url, 'Open the Email screen')}", u.email) == "sent"
    return n


def paused(row: AppEmail, what: str) -> None:
    """canopy stopped a message, an app or the whole server by itself: tell those who can look."""
    if what == "server":
        said = control.server().paused_reason
        for u in User.objects.filter(is_superuser=True, is_active=True).exclude(email=""):
            _send("Canopy paused all app email", f"{said}. No app sends email until a canopy admin starts it again.\n",
                  f"<p>{escape(said)}. No app sends email until a canopy admin starts it again.</p>", u.email)
        return
    inst = row.installation
    if inst is None:
        return
    if what == "app":
        said, thing = control.app_row(inst).paused_reason, f"email from {inst.name}"
    else:
        said, thing = control.approval(inst, row.action, row.effect).paused_reason, f"“{row.name}” in {inst.name}"
    _tell([*keepers(inst), *admins(inst)], f"Canopy paused {thing}",
          f"Canopy paused {thing} ({inst.workspace.display_name}): {said}. What it writes now is held until an admin "
          "starts it again.", inst)


def summaries(now=None) -> int:
    """One message a day per app that has mail held since the last one. Returns how many were sent."""
    now = now or timezone.now()
    sent = 0
    for inst in AppInstallation.objects.filter(emails__state=AppEmail.HELD).distinct().select_related("workspace"):
        row = control.app_row(inst, make=True)
        if row.summary_sent_at and row.summary_sent_at > now - SUMMARY_EVERY:
            continue
        held = AppEmail.objects.filter(installation=inst, state=AppEmail.HELD)
        if row.summary_sent_at and not held.filter(created_at__gt=row.summary_sent_at).exists():
            continue
        # Taken before the sends: two web processes at once tell nobody twice.
        taken = type(row).objects.filter(pk=row.pk, summary_sent_at=row.summary_sent_at).update(summary_sent_at=now)
        if not taken:
            continue
        why = Counter(r["reasons"][0]["text"] if r["reasons"] else "held" for r in held.values("reasons"))
        n = sum(why.values())
        lines = "; ".join(f"{c} because {t}" for t, c in why.most_common(5))
        sent += _tell(keepers(inst), f"{n} email{'s' if n != 1 else ''} held in {inst.name}",
                      f"{inst.name} ({inst.workspace.display_name}) wrote {n} email{'s' if n != 1 else ''} that "
                      f"{'are' if n != 1 else 'is'} waiting for a person: {lines}.", inst)
    return sent
