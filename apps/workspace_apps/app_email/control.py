"""The four switches, an admin's approval of each message, suppressed addresses and the caps.

Every question here is asked when a row is written and again when it is claimed. Under the claim it is asked
holding the server row's lock (`lock_server`), so two workers cannot both take the last place under a cap.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.workspaces.models import Workspace

from ..models import AppEmail, AppEmailApproval, AppEmailControl, AppEmailSuppression, AppInstallation
from . import checks, words

Reason = checks.Reason
DAY, HOUR = dt.timedelta(days=1), dt.timedelta(hours=1)

#: Messages handed to the provider in a day (the last two: from public and link actions alone). Only a canopy
#: admin raises one, for the server, a workspace or an app (`AppEmailControl.limits`).
DEFAULTS = {"recipient": 10, "person": 200, "action": 300, "app": 500, "workspace": 1000, "server": 5000,
            "outside_recipient": 2, "outside_app_hour": 30}
MAX_LIMIT = 20_000

#: An app stops by itself at either, over a week.
WEEK = dt.timedelta(days=7)
PAUSE_BOUNCES, PAUSE_BOUNCE_RATE, PAUSE_COMPLAINTS = 3, 0.05, 2
#: The whole server stops at these, under the provider's own review lines (5 % and 0.1 %).
SERVER_MIN_SENDS, SERVER_BOUNCE_RATE, SERVER_COMPLAINTS = 100, 0.04, 5


# --- rows ----------------------------------------------------------------------------------


def server() -> AppEmailControl:
    row, _ = AppEmailControl.objects.get_or_create(key="server", defaults={"on": True, "salt": secrets.token_hex(32)})
    return row


def lock_server() -> AppEmailControl:
    server()
    return AppEmailControl.objects.select_for_update().get(key="server")


def workspace_row(slug: str, *, make: bool = False) -> AppEmailControl | None:
    if make:
        return AppEmailControl.objects.get_or_create(key=f"ws:{slug}", defaults={"on": True, "workspace_id": slug})[0]
    return AppEmailControl.objects.filter(key=f"ws:{slug}").first()


def workspace_exists(slug: str) -> bool:
    return Workspace.objects.filter(slug=slug).exists()


def app_of(inst: AppInstallation) -> str:
    """Which app this is, for as long as the workspace has it or installs it again."""
    return f"{inst.workspace_id}/{inst.key}"


def app_row(inst: AppInstallation, *, make: bool = False) -> AppEmailControl | None:
    key = f"app:{app_of(inst)}"
    if make:
        return AppEmailControl.objects.get_or_create(key=key, defaults={"workspace_id": inst.workspace_id})[0]
    return AppEmailControl.objects.filter(key=key).first()


def to_hash(address: str) -> str:
    """The salted hash an address is counted and suppressed by. The salt lives in the database, so changing
    `SECRET_KEY` never forgets who asked for no more email."""
    return hmac.new(server().salt.encode(), address.strip().lower().encode(), hashlib.sha256).hexdigest()


# --- the switches --------------------------------------------------------------------------


def server_off(*, probe: bool = False) -> Reason | None:
    if not getattr(settings, "WORKSPACE_APPS_SEND_EMAIL", False):
        return Reason("off_server", "app email is off on this server", hard=True)
    if not getattr(settings, "WORKSPACE_APPS_SES_CONFIGURATION_SET", ""):
        return Reason("off_server", "this server cannot hear about bounced app email, so it sends none", hard=True)
    row = server()
    if not row.on:
        return Reason("off_server", "a canopy admin stopped app email on this server", hard=True)
    if row.paused_reason:
        return Reason("paused_server", f"canopy paused all app email: {row.paused_reason}", hard=True)
    if not probe and row.events_heard_at is None:
        return Reason("off_server", "a canopy admin has not yet checked that bounced app email is reported here", hard=True)
    return None


def workspace_off(slug: str) -> Reason | None:
    row = workspace_row(slug)
    if row is not None and not row.on:
        return Reason("off_workspace", "an admin stopped app email in this workspace", hard=True)
    return None


def app_off(inst: AppInstallation) -> Reason | None:
    if not inst.enabled:
        return Reason("off_app", "the app is switched off", hard=True)
    row = app_row(inst)
    if row is None or not row.on:
        return Reason("off_app", "email is off for this app", hard=True)
    return None


def off(inst: AppInstallation) -> Reason | None:
    """The first switch that is off, or None. A pause is not off: its mail waits (`waiting`)."""
    return server_off() or workspace_off(inst.workspace_id) or app_off(inst)


def approval(inst: AppInstallation, action: str, effect: int) -> AppEmailApproval | None:
    return AppEmailApproval.objects.filter(installation=inst, action=action, effect=effect).first()


def action_stopped(inst: AppInstallation, action: str, effect: int) -> Reason | None:
    row = approval(inst, action, effect)
    if row is not None and row.stopped:
        return Reason("off_action", "an admin switched this message off", hard=True)
    return None


def waiting(inst: AppInstallation, m: dict, action: str, effect: int) -> list[Reason]:
    """What holds a message although every switch is on: a pause, or no approval of it as it is now."""
    row, app = approval(inst, action, effect), app_row(inst)
    out = []
    if app is not None and app.paused_reason:
        out.append(Reason("paused", f"canopy paused this app's email: {app.paused_reason}", hard=True))
    if row is not None and row.paused_reason:
        out.append(Reason("paused", f"canopy paused this message: {row.paused_reason}", hard=True))
    if row is None:
        out.append(Reason("not_approved", "an admin has not approved this message yet", hard=True))
    elif row.digest != words.digest(inst, m, action, effect):
        out.append(Reason("not_approved", "this message changed since an admin approved it", hard=True))
    return out


# --- who gets none -------------------------------------------------------------------------

_SUPPRESSED = {AppEmailSuppression.BOUNCED: "email to this address has bounced",
               AppEmailSuppression.COMPLAINED: "this person reported app email as spam",
               AppEmailSuppression.STOPPED: "this person asked for no more app email"}


def suppressed(address: str, hashed: str, inst: AppInstallation | None) -> Reason | None:
    from apps.common import email as common_email  # noqa: PLC0415 — the registry of test people's addresses

    if address and common_email.suppressed([address]):
        return Reason("test_person", "this is a test person: canopy sends them no email", hard=True)
    row = (AppEmailSuppression.objects.filter(to_hash=hashed)
           .filter(app__in=["", app_of(inst)] if inst else [""]).order_by("app").first())
    return Reason("suppressed", _SUPPRESSED[row.reason], hard=True) if row else None


def suppress(hashed: str, reason: str, app: str = "") -> None:
    row, made = AppEmailSuppression.objects.get_or_create(to_hash=hashed, app=app, defaults={"reason": reason})
    # A bounce or a complaint outlasts a person's own stop, which they may take back.
    if not made and row.reason == AppEmailSuppression.STOPPED and reason != AppEmailSuppression.STOPPED:
        row.reason = reason
        row.save(update_fields=["reason"])


# --- the caps ------------------------------------------------------------------------------


def limits(inst: AppInstallation | None) -> dict:
    out = dict(DEFAULTS)
    keys = ["server"] + ([f"ws:{inst.workspace_id}", f"app:{app_of(inst)}"] if inst else [])
    rows = {r.key: r.limits or {} for r in AppEmailControl.objects.filter(key__in=keys)}
    for k in keys:  # the narrowest wins
        out.update({n: v for n, v in rows.get(k, {}).items() if n in DEFAULTS})
    return out


def over_cap(row: AppEmail, *, now=None, waiting_too: bool = False) -> Reason | None:
    """The first cap this message would pass. `waiting_too` also counts what is queued, for the answer given when it
    is written; the claim counts only what went."""
    now = now or timezone.now()
    lim = limits(row.installation)
    went = Q(claimed_at__gte=now - DAY, state__in=AppEmail.WENT)
    if waiting_too:
        went |= Q(state=AppEmail.QUEUED)
    base = AppEmail.objects.filter(went).exclude(pk=row.pk)

    def full(name: str, said: str, **where) -> Reason | None:
        if base.filter(**where).count() >= lim[name]:
            return Reason("cap", f"{said} ({lim[name]} a day): it can go when there is room again", hard=True)
        return None

    if row.kind == AppEmail.TEST:
        return full("person", "you have sent as many as one person may", actor=row.actor) if row.actor_id else None
    app = row.app
    found = (full("recipient", "this person has had as many app emails as one person may get", to_hash=row.to_hash)
             or (full("person", "you have sent as many as one person may", actor=row.actor, outside=False)
                 if row.actor_id and not row.outside else None)
             or full("action", "this message has been sent as often as one message may", app=app,
                     action=row.action, outside=row.outside)
             or full("app", "the app has sent as many as one app may", app=app)
             or full("workspace", "the workspace has sent as many as one workspace may",
                     app__startswith=app.partition("/")[0] + "/")
             or full("server", "canopy has sent as many app emails as it may"))
    if found or not row.outside:
        return found
    if base.filter(outside=True, to_hash=row.to_hash, app=app, action=row.action).count() >= lim["outside_recipient"]:
        return Reason("cap", "a visitor's form has already sent this to that address today", hard=True)
    hour = base.filter(outside=True, app=app, created_at__gte=now - HOUR).count()
    if hour >= lim["outside_app_hour"]:
        return Reason("cap", "visitors have set off as many emails as they may in an hour", hard=True)
    return None


# --- changing a switch ---------------------------------------------------------------------


def _end(qs, code: str, text: str) -> int:
    """Cancel what is queued or held: nothing written while a switch was on goes out after it went off."""
    n = 0
    for row in qs.filter(state__in=(AppEmail.QUEUED, AppEmail.HELD)).select_for_update():
        row.state, row.ended_at = AppEmail.CANCELLED, timezone.now()
        row.reasons = [Reason(code, text, hard=True).out()]
        row.save(update_fields=["state", "ended_at", "reasons"])
        n += 1
    return n


@transaction.atomic
def set_app(inst: AppInstallation, *, on: bool | None, user, reply_to: str | None = None) -> int:
    """Returns how many waiting messages turning it off cancelled. Turning it on also ends a pause; `on=None` leaves
    the switch and the pause as they are."""
    lock_server()
    row = app_row(inst, make=True)
    was_on = row.on
    if reply_to is not None:
        row.reply_to = reply_to
    row.changed_by = user
    if on is not None:
        row.on, row.paused_reason = on, ""
    row.save()
    if on is None or (on and was_on):
        return 0
    return _end(AppEmail.objects.filter(installation=inst), "off_app", "email was switched off for this app")


@transaction.atomic
def removed(inst: AppInstallation) -> None:
    """The app is being removed: nothing of it goes out, who its emails were to and what they said is erased, and
    installed again it starts off."""
    mine = AppEmail.objects.filter(installation=inst)
    if mine.exists():
        lock_server()
        _end(mine, "deleted", "the app was removed before it was due")
        mine.update(to="", subject="", body="", ics="", why="", used={}, guard={}, erased_at=timezone.now())
    AppEmailControl.objects.filter(key=f"app:{app_of(inst)}").update(on=False, reply_to="", changed_by=None)


@transaction.atomic
def set_workspace(slug: str, *, on: bool, user) -> int:
    lock_server()
    row = workspace_row(slug, make=True)
    row.on, row.changed_by = on, user
    row.save()
    return 0 if on else _end(AppEmail.objects.filter(app__startswith=f"{slug}/"), "off_workspace",
                             "app email was stopped in this workspace")


@transaction.atomic
def set_server(*, on: bool, user) -> int:
    row = lock_server()
    row.on, row.changed_by, row.paused_reason = on, user, ""
    row.save()
    return 0 if on else _end(AppEmail.objects.all(), "off_server", "app email was stopped on this server")


@transaction.atomic
def set_message(inst: AppInstallation, m: dict, *, action: str, effect: int, digest: str, user, stopped: bool) -> None:
    """Approve one message as the admin saw it (`digest`), or switch it off."""
    lock_server()
    try:
        now_is = words.digest(inst, m, action, effect)
    except (KeyError, IndexError):
        raise LookupError("the app has no such message") from None
    if stopped:
        AppEmailApproval.objects.update_or_create(installation=inst, action=action, effect=effect,
                                                  defaults={"stopped": True}, create_defaults={"stopped": True, "digest": ""})
        _end(AppEmail.objects.filter(installation=inst, action=action, effect=effect), "off_action",
             "this message was switched off")
        return
    if digest != now_is:
        raise ValueError("this message changed while you were reading it: read it again")
    AppEmailApproval.objects.update_or_create(
        installation=inst, action=action, effect=effect,
        defaults={"stopped": False, "paused_reason": "", "digest": now_is, "approved_by": user,
                  "approved_at": timezone.now()})


# --- stopping by itself --------------------------------------------------------------------


def judge(row: AppEmail) -> str:
    """After a permanent bounce or a complaint about `row`: pause what sent it if it is over the line. Returns what was
    paused: "", "message", "app" or "server". Mail a visitor set off pauses only its own message, so nobody
    outside can stop an app by feeding a form dead addresses."""
    since = timezone.now() - WEEK
    week = AppEmail.objects.filter(kind=AppEmail.APP, claimed_at__gte=since, state__in=AppEmail.WENT)

    def why(qs, *, share: float, bounces: int, complaints: int, least: int = 0) -> str:
        n = qs.count()
        b, c = qs.filter(delivery="bounced").count(), qs.filter(delivery="complained").count()
        if c >= complaints:
            return f"{c} people reported it as spam this week"
        if n >= least and b >= bounces and b > n * share:
            return f"{b} of {n} messages bounced this week"
        return ""

    paused = ""
    if row.app and row.outside:
        own = week.filter(app=row.app, action=row.action, effect=row.effect, outside=True)
        said = why(own, share=PAUSE_BOUNCE_RATE, bounces=PAUSE_BOUNCES, complaints=PAUSE_COMPLAINTS)
        if said and AppEmailApproval.objects.filter(installation=row.installation_id, action=row.action, effect=row.effect,
                                                    paused_reason="").update(paused_reason=said):
            paused = "message"
    elif row.app:
        said = why(week.filter(app=row.app, outside=False), share=PAUSE_BOUNCE_RATE,
                   bounces=PAUSE_BOUNCES, complaints=PAUSE_COMPLAINTS)
        if said and AppEmailControl.objects.filter(key=f"app:{row.app}", paused_reason="") \
                .update(paused_reason=said):
            paused = "app"
    said = why(week, share=SERVER_BOUNCE_RATE, bounces=1, complaints=SERVER_COMPLAINTS, least=SERVER_MIN_SENDS)
    if said and AppEmailControl.objects.filter(key="server", paused_reason="").update(paused_reason=said):
        paused = "server"
    return paused
