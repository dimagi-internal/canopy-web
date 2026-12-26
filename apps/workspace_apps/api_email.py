"""An app's Email screen, the switches above it, and the page an email's "stop" link opens.

The rules are `app_email/`; design: docs/architecture/app-email.md.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from django.core import signing
from django.http import HttpRequest, HttpResponse
from django.utils.html import escape
from ninja import Router, Schema
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate

from . import access, services
from .api import _installation, _member_or_404, _require_maintain
from .app_email import control, outbox, screen, sender
from .models import LIVE, AppEmail, AppEmailControl, AppEmailSuppression, AppInstallation

router = Router(auth=session_auth, tags=["workspace-apps"])
stop_router = Router(tags=["workspace-apps"])


class EmailReasonOut(Schema):
    code: str
    text: str
    #: It cannot be waived from the Email screen.
    hard: bool = False


class EmailSampleOut(Schema):
    to: str
    subject: str
    body: str
    invite: bool = False
    problems: list[EmailReasonOut] = []


class AppMessageOut(Schema):
    """One email the app can send."""
    action: str
    effect: int
    name: str
    action_label: str
    to: str
    set_off_by: str
    #: A visitor or a link holder sets it off, not a member.
    outside: bool
    #: The person may write their own words for one send.
    own_words: bool
    bulk: bool
    delayable: bool
    why: str
    setting: str
    setting_on: bool
    subject: str
    body: str
    #: As it reads on the app's own made-up records.
    sample: EmailSampleOut | None = None
    digest: str
    state: Literal["new", "changed", "approved", "stopped", "paused"]
    paused_reason: str = ""
    approved_by: str = ""
    approved_at: dt.datetime | None = None


class AppEmailScreenOut(Schema):
    #: Why this server sends no app email, or "".
    server_off: str
    workspace_on: bool
    on: bool
    paused_reason: str
    reply_to: str
    changed_by: str
    changed_at: dt.datetime | None = None
    may_turn_on: bool
    may_stop_workspace: bool
    sender: str
    messages: list[AppMessageOut]
    counts: dict[str, int]
    sent_today: int
    limits: dict[str, int]


class ApprovedIn(Schema):
    action: str
    effect: int
    #: The message as the admin read it (`AppMessageOut.digest`).
    digest: str


class AppEmailPatch(Schema):
    on: bool | None = None
    reply_to: str | None = None
    #: The messages the admin read and allows; the others stay held or stopped as they are.
    approve: list[ApprovedIn] = []


class AppMessagePatch(Schema):
    stopped: bool
    digest: str = ""


class AppEmailOut(Schema):
    id: int
    state: str
    status: str
    name: str
    kind: str
    action: str
    record: int | None = None
    collection: str
    to: str
    subject: str
    body: str
    #: The caller's app role does not read the record this is about, so who and what are left out.
    hidden: bool
    erased: bool
    invite: bool
    reasons: list[EmailReasonOut]
    releasable: bool
    send_at: dt.datetime
    created_at: dt.datetime
    ended_at: dt.datetime | None = None
    by: str
    released_by: str


class EmailActIn(Schema):
    ids: list[int]
    do: Literal["release", "discard"]


class EmailActResult(Schema):
    id: int
    ok: bool
    status: str


class MessageRef(Schema):
    action: str
    effect: int = 0


class SwitchIn(Schema):
    on: bool


class ServerEmailOut(Schema):
    on: bool
    off_reason: str
    paused_reason: str
    events_heard_at: dt.datetime | None = None
    limits: dict[str, int]
    counts: dict[str, int]


class ServerEmailPatch(Schema):
    on: bool | None = None
    #: {name: messages a day} to raise or lower; `workspace` and `key` narrow it to a workspace or one app.
    limits: dict[str, int] | None = None
    workspace: str = ""
    key: str = ""


def _maintained(request: HttpRequest, workspace: str, key: str) -> AppInstallation:
    inst = _installation(request, workspace, key, enabled=False)
    _require_maintain(request, inst)
    return inst


def _require_admin_person(request: HttpRequest, inst: AppInstallation) -> None:
    if not access.may_manage(request.user, inst.workspace_id):
        raise HttpError(403, "letting an app send email needs the workspace's admin")
    if not screen.may_turn_on(request.user, inst):
        raise HttpError(403, "a person has to do this: an agent cannot let an app send email")


def _screen(inst: AppInstallation, user) -> dict:
    return screen.overview(inst, services.manifest_for(inst, LIVE), user)


@router.get("/workspace-apps/{workspace}/{key}/email", response=AppEmailScreenOut,
            summary="Every email an app can send, whether it may, and what is waiting")
@gate("member")
def get_workspace_app_email(request: HttpRequest, workspace: str, key: str) -> dict:
    """For the app's maintainers and admins. Each message is shown as it reads on the app's sample records."""
    return _screen(_maintained(request, workspace, key), request.user)


@router.patch("/workspace-apps/{workspace}/{key}/email", response=AppEmailScreenOut,
              summary="Turn an app's email on or off, approve its messages, set who reads replies")
@gate("integrations", setting=True)
def update_workspace_app_email(request: HttpRequest, workspace: str, key: str, payload: AppEmailPatch) -> dict:
    """On and approving are for a workspace admin who is a person; a maintainer may turn it off. Turning it off
    cancels everything waiting, and nothing written while it was off is ever sent. Turning it on needs a
    `reply_to` a person reads and also ends a pause. 409 when a message changed since it was read."""
    inst = _maintained(request, workspace, key)
    if payload.on is not False or payload.approve or payload.reply_to is not None:
        _require_admin_person(request, inst)
    m = services.manifest_for(inst, LIVE)
    now = control.app_row(inst)
    reply_to = (payload.reply_to if payload.reply_to is not None else now.reply_to if now else "").strip().lower()
    if payload.on or payload.reply_to is not None:
        problem = screen.reply_to_problem(reply_to, inst, request.user)
        if problem:
            raise HttpError(422, f"reply_to: {problem}")
    for one in payload.approve:
        _set_message(inst, m, one.action, one.effect, digest=one.digest, user=request.user, stopped=False)
    if payload.on is not None or payload.reply_to is not None:
        control.set_app(inst, on=payload.on, user=request.user, reply_to=reply_to if payload.on is not False else None)
    return _screen(inst, request.user)


def _set_message(inst, m, action, effect, **kw) -> None:
    try:
        control.set_message(inst, m, action=action, effect=effect, **kw)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc


@router.patch("/workspace-apps/{workspace}/{key}/email/messages/{action}/{effect}", response=AppEmailScreenOut,
              summary="Approve one of an app's emails, or switch it off")
@gate("integrations", setting=True)
def update_workspace_app_message(request: HttpRequest, workspace: str, key: str, action: str, effect: int,
                                 payload: AppMessagePatch) -> dict:
    """`stopped: true` (a maintainer may) cancels what of it is waiting; `stopped: false` with the `digest` that
    was read approves it (an admin who is a person). 409 when it changed since."""
    inst = _maintained(request, workspace, key)
    if not payload.stopped:
        _require_admin_person(request, inst)
    _set_message(inst, services.manifest_for(inst, LIVE), action, effect, digest=payload.digest, user=request.user,
                 stopped=payload.stopped)
    return _screen(inst, request.user)


@router.get("/workspace-apps/{workspace}/{key}/email/outbox", response=list[AppEmailOut],
            summary="An app's emails: held, scheduled, sent, refused")
@gate("member")
def list_workspace_app_emails(request: HttpRequest, workspace: str, key: str, state: str = "", limit: int = 100,
                              before: int | None = None) -> list[dict]:
    """For the app's maintainers and admins. `state`: a comma list (held, queued, sent, refused, …)."""
    inst = _maintained(request, workspace, key)
    states = [s for s in state.split(",") if s]
    if set(states) - {s for s, _ in AppEmail.STATES}:
        raise HttpError(422, "no such state")
    return screen.listed(inst, services.manifest_for(inst, LIVE), request.user, states=states,
                         limit=max(1, min(limit, 500)), before=before)


@router.post("/workspace-apps/{workspace}/{key}/email/outbox", response=list[EmailActResult],
             summary="Release or discard an app's waiting emails, one or many")
@gate("member", "app-guest", kind="content",
      viewer_write="a person may stop or release what they set off themselves; the rest is the app's maintainers'")
def act_on_workspace_app_emails(request: HttpRequest, workspace: str, key: str, payload: EmailActIn) -> list[dict]:
    """`release` sends a held message past reasons a person may judge (never a cap, a suppressed address or a missing
    approval) and records who did it; an agent's own login cannot. `discard` stops one that is held or has not gone yet: the undo. Maintainers act on
    any; anyone else only on messages they set off."""
    inst = _installation(request, workspace, key, enabled=False, guest_ok=True)
    if payload.do == "release" and hasattr(request.user, "agent_identity"):
        raise HttpError(403, "a person has to release a held email")
    if not payload.ids or len(payload.ids) > 500:
        raise HttpError(422, "name 1 to 500 emails")
    rows = AppEmail.objects.filter(installation=inst, pk__in=payload.ids)
    if not access.may_maintain(request.user, inst):
        rows = rows.filter(actor=request.user)
    known = set(rows.values_list("pk", flat=True))
    do = outbox.release if payload.do == "release" else outbox.discard
    out = []
    for pk in dict.fromkeys(payload.ids):
        if pk not in known:
            out.append({"id": pk, "ok": False, "status": "no such email"})
            continue
        try:
            out.append({"id": pk, "ok": True, "status": outbox.status(do(pk, inst, request.user))})
        except outbox.NotNow as exc:
            out.append({"id": pk, "ok": False, "status": str(exc)})
    return out


@router.post("/workspace-apps/{workspace}/{key}/email/test", response=EmailActResult,
             summary="Send yourself one of an app's emails, as it reads on made-up data")
@gate("member", kind="action", viewer_write="an app's maintainer may be a viewer; it goes to the caller's own address")
def test_workspace_app_email(request: HttpRequest, workspace: str, key: str, payload: MessageRef) -> dict:
    """Only ever to the caller's own address. Works before the app's email is on, but not while the server's or the
    workspace's is off."""
    inst = _maintained(request, workspace, key)
    try:
        row = screen.test_send(inst, services.manifest_for(inst, LIVE), payload.action, payload.effect, request.user)
    except LookupError as exc:
        raise HttpError(404, str(exc)) from exc
    except outbox.NotNow as exc:
        raise HttpError(409, str(exc)) from exc
    return {"id": row.pk, "ok": True, "status": f"on its way to {row.to}"}


@router.patch("/workspace-app-email/{workspace}", response=SwitchIn,
              summary="Stop or allow email from every app of a workspace")
@gate("integrations", setting=True)
def update_workspace_apps_email(request: HttpRequest, workspace: str, payload: SwitchIn) -> dict:
    """Stopping cancels everything waiting. Allowing it again starts nothing by itself: each app keeps its own switch."""
    _member_or_404(request, workspace)
    if not access.may_manage(request.user, workspace):
        raise HttpError(403, "this needs the workspace's integrations permission (admin)")
    if payload.on and hasattr(request.user, "agent_identity"):
        raise HttpError(403, "a person has to do this: an agent cannot let apps send email")
    control.set_workspace(workspace, on=payload.on, user=request.user)
    return {"on": payload.on}


# --- the server ----------------------------------------------------------------------------


def _require_canopy_admin(request: HttpRequest) -> None:
    if not request.user.is_superuser:
        raise HttpError(403, "only a canopy admin may do this")


def _server_out() -> dict:
    row, off = control.server(), control.server_off()
    states = AppEmail.objects.values_list("state", flat=True)
    return {"on": row.on, "off_reason": off.text if off else "", "paused_reason": row.paused_reason,
            "events_heard_at": row.events_heard_at, "limits": control.limits(None),
            "counts": {s: states.filter(state=s).count() for s, _ in AppEmail.STATES}}


@router.get("/app-email-server", response=ServerEmailOut, summary="App email on this whole server")
@gate("superuser")
def get_app_email_server(request: HttpRequest) -> dict:
    _require_canopy_admin(request)
    return _server_out()


@router.patch("/app-email-server", response=ServerEmailOut, summary="Stop all app email, or change a daily limit")
@gate("superuser", setting=True)
def update_app_email_server(request: HttpRequest, payload: ServerEmailPatch) -> dict:
    _require_canopy_admin(request)
    if payload.limits is not None:
        bad = [k for k, v in payload.limits.items() if k not in control.DEFAULTS or not 0 <= v <= control.MAX_LIMIT]
        if bad:
            raise HttpError(422, f"limits: {', '.join(bad)} (known: {', '.join(control.DEFAULTS)}; 0 to {control.MAX_LIMIT})")
        row = control.server()
        if payload.key:
            inst = AppInstallation.objects.filter(workspace_id=payload.workspace, key=payload.key).first()
            if inst is None:
                raise HttpError(404, "no such app")
            row = control.app_row(inst, make=True)
        elif payload.workspace:
            if not control.workspace_exists(payload.workspace):
                raise HttpError(404, "no such workspace")
            row = control.workspace_row(payload.workspace, make=True)
        AppEmailControl.objects.filter(pk=row.pk).update(limits={**(row.limits or {}), **payload.limits})
    if payload.on is not None:
        control.set_server(on=payload.on, user=request.user)
    return _server_out()


@router.post("/app-email-server/probe", response=EmailActResult,
             summary="Check that a bounced app email is reported back (the mail provider's own test address)")
@gate("superuser", kind="action")
def probe_app_email_server(request: HttpRequest) -> dict:
    """App email stays off on a server until this bounce has come back once."""
    _require_canopy_admin(request)
    try:
        row = sender.probe(request.user)
    except outbox.NotNow as exc:
        raise HttpError(409, str(exc)) from exc
    return {"id": row.pk, "ok": True, "status": "sent to the provider's bouncing address: look again in a minute"}


# --- "stop these emails" -------------------------------------------------------------------

_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="robots" content="noindex">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>
body{{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:12vh auto;padding:0 1.25rem;color:#1c1917;background:#fff}}
h1{{font-size:1.35rem}}form{{margin:.75rem 0}}button{{font:inherit;padding:.6rem 1rem;border:1px solid #a8a29e;border-radius:.4rem;
background:#fff;color:inherit;width:100%;text-align:left}}button.main{{background:#1c1917;color:#fff}}
@media(prefers-color-scheme:dark){{body,button{{background:#1c1917;color:#f5f5f4}}button.main{{background:#f5f5f4;color:#1c1917}}}}
</style></head><body><h1>{title}</h1>{body}</body></html>"""


def _page(title: str, body: str, status: int = 200) -> HttpResponse:
    out = HttpResponse(_PAGE.format(title=escape(title), body=body), status=status)
    out["Referrer-Policy"] = "no-referrer"
    out["Cache-Control"] = "no-store"
    out["X-Robots-Tag"] = "noindex"
    return out


def _press(do: str, label: str, main: bool = False) -> str:
    return (f'<form method="post"><button name="do" value="{do}"{" class=main" if main else ""}>'
            f"{escape(label)}</button></form>")


def _stop_token(token: str) -> tuple[str, str, AppInstallation | None] | None:
    """(the address's hash, the app it came from, that app if it is still here)."""
    try:
        raw = signing.loads(token, salt=sender.STOP_SALT)
        hashed, app = str(raw["h"]), str(raw["a"])
    except (signing.BadSignature, KeyError, TypeError):
        return None
    workspace, _, key = app.partition("/")
    return hashed, app, AppInstallation.objects.select_related("workspace").filter(workspace_id=workspace, key=key).first()


@stop_router.get("/-/email-stop/{token}", summary="The page an app email's stop link opens")
@gate("signed-link")
def show_app_email_stop(request: HttpRequest, token: str) -> HttpResponse:
    """Changes nothing: a mail scanner opens every link."""
    found = _stop_token(token)
    if found is None:
        return _page("This link is not valid", "<p>Copy the whole link from the email and try again.</p>", 404)
    hashed, app, inst = found
    rows = list(AppEmailSuppression.objects.filter(to_hash=hashed, reason=AppEmailSuppression.STOPPED))
    if any(not r.app for r in rows):
        return _page("You get no more of these emails", "<p>No app on Canopy emails this address.</p>"
                     + _press("undo", "I want them again"))
    name = f"{inst.name} ({inst.workspace.display_name})" if inst else "this app"
    if any(r.app == app for r in rows):
        return _page("You get no more of these emails", f"<p>{escape(name)} no longer emails this address.</p>"
                     + _press("all", "Stop emails from every app on Canopy") + _press("undo", "I want them again"))
    return _page("Stop these emails?", "<p>The people who use the app may still write to you themselves.</p>"
                 + _press("all", "Stop all emails from apps on Canopy", main=True)
                 + (_press("app", f"Stop only emails from {name}") if inst else ""))


@stop_router.post("/-/email-stop/{token}", summary="Stop app email to one address, or take that back")
@gate("signed-link", kind="content")
def act_app_email_stop(request: HttpRequest, token: str) -> HttpResponse:
    """`do`: all (also a mail app's one-click unsubscribe), app or undo. Undo takes back only the
    person's own stop, never a bounce or a complaint."""
    found = _stop_token(token)
    if found is None:
        return _page("This link is not valid", "<p>Copy the whole link from the email and try again.</p>", 404)
    hashed, app, _inst = found
    do = request.POST.get("do") or "all"
    mine = AppEmailSuppression.objects.filter(to_hash=hashed, reason=AppEmailSuppression.STOPPED)
    if do == "undo":
        mine.delete()
        return _page("You will get them again", "<p>Emails from apps on Canopy may reach this address again.</p>")
    control.suppress(hashed, AppEmailSuppression.STOPPED, app if do == "app" else "")
    return _page("Done: no more of these emails", "<p>Anything not sent yet is stopped too.</p>"
                 + _press("undo", "I want them again"))

