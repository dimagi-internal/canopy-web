"""`/api/me/alerts/` — the persisted things that need you (`apps/attention/alerts.py`).

A user-level view like `/api/me/attention/`: read once per organisation
(`wsvc.each_organisation`), each row labelled with its `organisation`. Who sees
an alert is the alert's workspace being one the caller may read AND its source
offering them an action; a row that fails either is a 404 by id, never a 403
that would say it exists.
"""
from __future__ import annotations

import datetime as dt
import logging
from typing import Literal

from django.contrib.auth import get_user_model
from django.http import HttpRequest
from django.utils import timezone
from django.utils.module_loading import import_string
from ninja import Router

from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_FORBIDDEN, TYPE_NOT_FOUND, ProblemError
from apps.api.route_gates import gate
from apps.workspaces import services as wsvc
from apps.workspaces.links import scoped_path

from . import alerts
from .models import Alert, AlertEvent
from .plain import refuse_jargon, refuse_relay
from .schemas import AlertActIn, AlertActionOut, AlertEventOut, AlertHandOffIn, AlertOut, AlertQuestionOut

logger = logging.getLogger(__name__)

router = Router(auth=session_auth, tags=["alerts"])

#: How long a dismissed alert stays on the `status=dismissed` list.
DISMISSED_WINDOW = dt.timedelta(days=7)
#: Dotted paths, so this framework app imports neither: the person an agent's own login is working
#: for now, and the passkey check of an answer only they may give.
ASKER = "apps.harness.turn_asker.asked_by"
IS_BROWSER = "apps.passkeys.stepup.is_browser"
REQUIRE_PASSKEY = "apps.passkeys.stepup.require_recent_step_up"
#: And whether the caller reads the conversation a question was asked in, and which one this request is made in.
READS_SESSION = "apps.canopy_sessions.alert_questions.reads"
ASKING_SESSION = "apps.canopy_sessions.alert_questions.asking_session"
#: What a list of alerts reads at once of them.
QUESTIONS = ("questions__session", "questions__agent")


def _users(ids) -> dict:
    return {u.pk: u for u in get_user_model().objects.filter(pk__in=set(ids))}


def _name(user) -> str:
    return (user.get_full_name() or "").strip() or user.email or user.get_username()


def _last_notify(alert: Alert) -> str:
    ev = alert.events.filter(kind=AlertEvent.NOTIFIED).order_by("-at", "-pk").first()
    if ev is None:
        return ""
    to = [int(i) for i in (ev.payload.get("to") or [])]
    by = ev.payload.get("by")
    users = _users(to + ([by] if by else []))
    names = ", ".join(_name(users[i]) for i in to if i in users) or "someone"
    at = timezone.localtime(ev.at).strftime("%H:%M")
    if by and by in users:
        return f"{_name(users[by])} asked {names} at {at}"
    return f"Notified {names} at {at}"


def _offered(alert: Alert, user) -> list[alerts.Action] | None:
    """The viewer's actions, or None when the source cannot be asked."""
    try:
        return alerts.visible_actions(alert, user)
    except LookupError:
        return None


def _dismiss_offered(alert: Alert, user) -> bool:
    try:
        return alerts.offers_dismiss(alert, user)
    except LookupError:
        return False


def _question_out(request: HttpRequest, alert: Alert, q: alerts.Question | None) -> AlertQuestionOut | None:
    """What the CALLER may know of it, never the person an agent reads for: that somebody was asked, when and by which
    agent, if they may see that agent; the words and the link only if they read that conversation. What a hand-off asked is in the alert's history,
    so whoever reads that reads the words."""
    if q is None:
        return None
    in_chat = q.session is not None and import_string(READS_SESSION)(request, q.session)
    words = q.words if in_chat or (q.handed and _reads_history(request, alert)) else ""
    url = scoped_path(q.session.workspace_id, f"/sessions/{q.session.pk}") if in_chat else ""
    agent = q.agent if in_chat or q.agent_workspace in wsvc.request_member_slugs(request) else ""
    return AlertQuestionOut(asked_at=q.asked_at, agent=agent, words=words, url=url)


def _out(request: HttpRequest, alert: Alert, user, organisation: str, actions: list[alerts.Action]) -> AlertOut:
    return AlertOut(
        id=alert.pk, kind=alert.kind, severity=alert.severity, title=alert.title, body=alert.body,
        details=alert.details, url=alert.url, page=alerts.page_path(alert), workspace=alert.workspace_id, organisation=organisation, scopes=list(alert.scopes),
        status=alert.status, first_seen_at=alert.first_seen_at, last_seen_at=alert.last_seen_at,
        occurrences=alert.occurrences, closed_by_email=alert.closed_by.email if alert.closed_by else "",
        closed_at=alert.closed_at,
        actions=[AlertActionOut(id=a.id, label=a.label, closes=a.closes, href=a.href, passkey=a.passkey) for a in actions],
        last_notify=_last_notify(alert),
        handler_agent=alert.handler_agent.slug if alert.handler_agent_id and alert.handler_agent else "",
        handler_email=alert.handler_user.email if alert.handler_user_id and alert.handler_user else "",
        needs_you=(alerts.needs_you(alert, user, actions) if alert.status == Alert.OPEN else alerts.NO),
        overdue=alerts.overdue(alert), question=_question_out(request, alert, alerts.open_question(alert)),
    )


def _visible(request: HttpRequest, alert_id: int) -> Alert:
    """The alert, if the caller may see it (404 otherwise): its workspace is one
    they are in, and — open — they are offered an action, or — dismissed — they
    are offered dismiss."""
    user = request.user
    alert = (Alert.objects.select_related("closed_by", "handler_agent__owner", "handler_user")
             .filter(pk=alert_id, workspace_id__in=wsvc.request_member_slugs(request)).first())
    if alert is not None:
        if alert.status == Alert.OPEN:
            ok = bool(_offered(alert, user)) or alerts.held_by(alert, user)
        elif alert.status == Alert.DISMISSED:
            ok = _dismiss_offered(alert, user)
        else:
            ok = False
        if ok:
            return alert
    raise ProblemError(404, "Alert not found", type_=TYPE_NOT_FOUND)


def _history_visible(request: HttpRequest, alert_id: int) -> Alert:
    """History is the audit trail (it must outlive the alert): visible when the
    workspace is the caller's and either it is their agent login's own alert or
    the source offers them any action, whatever the alert's status."""
    alert = (Alert.objects.select_related("closed_by", "handler_agent__owner", "handler_user")
             .filter(pk=alert_id, workspace_id__in=wsvc.request_member_slugs(request)).first())
    if alert is not None:
        try:
            if alerts.held_by(alert, request.user) or alerts.source_for(alert.kind).actions(alert, request.user):
                return alert
        except LookupError:
            pass
    raise ProblemError(404, "Alert not found", type_=TYPE_NOT_FOUND)


def _reads_history(request: HttpRequest, alert: Alert) -> bool:
    try:
        _history_visible(request, alert.pk)
    except ProblemError:
        return False
    return True


def _handed_to_asker(request: HttpRequest):
    """`(person, their open alerts)` for an agent working for a person now (the login canopy-web
    issued for their running turn proves it): only what was handed to that person. `(None, none)`
    for anyone else."""
    on_behalf = import_string(ASKER)(request.user)
    person = on_behalf.user if on_behalf is not None else None
    qs = (Alert.objects.select_related("closed_by", "handler_agent__owner", "handler_user")
          .prefetch_related(*QUESTIONS))
    if person is None:
        return None, qs.none()
    return person, qs.filter(status=Alert.OPEN, handler_user=person,
                             workspace_id__in=wsvc.user_workspace_slugs(person))


def _readable(request: HttpRequest, alert_id: int):
    """`(whose it is read as, the alert)` for `get_alert`; 404 for who may not read it."""
    person, theirs = _handed_to_asker(request)
    alert = theirs.filter(pk=alert_id).first()
    return (person, alert) if alert is not None else (request.user, _history_visible(request, alert_id))


def question_for(request: HttpRequest, alert: Alert | None) -> AlertQuestionOut | None:
    """`alert`'s open question on a page about its subject: what `get_alert` gives this caller, None when that is a 404."""
    try:
        return _question_out(request, alert, alerts.open_question(_readable(request, alert.pk)[1])) if alert else None
    except ProblemError:
        return None


def _organisation(alert: Alert) -> str:
    return wsvc.tree_roots({alert.workspace_id}).get(alert.workspace_id, alert.workspace_id)


@router.get("/", response=list[AlertOut], summary="Alerts that need you")
# the caller's own list; each alert's source decides what this viewer is offered, and no action means no row
@gate("self")
def list_alerts(request: HttpRequest, scope: str | None = None,
                status: Literal["open", "dismissed"] = "open", for_asker: bool = False) -> list[AlertOut]:
    """Open alerts you are offered an action on (an agent also gets the ones it has), in the workspaces you are in,
    most severe first (`blocking`, `action`, `setup`), then most recently raised
    (`first_seen_at`), then id — a stable order, since every reconciled alert
    shares the tick's `last_seen_at`. `scope` keeps
    those whose `scopes` include it. `status=dismissed` lists what was dismissed
    in the last 7 days that you could dismiss (so you can `undismiss` it). A
    `workspace:<slug>` scope also keeps alerts in any workspace below that one;
    other scopes match exactly. `for_asker=true` is for an agent in a turn a person asked for: the
    open alerts that person has been handed, with the actions that are theirs, so you can explain one.
    You can't act on those as yourself. `question` on a row: a person has already been asked about that alert
    (`get_alert`)."""
    user = request.user
    if for_asker:
        person, theirs = _handed_to_asker(request)
        return [_out(request, a, person, _organisation(a), _offered(a, person) or [])
                for a in theirs.order_by("-first_seen_at", "pk")]
    # A parent's screen (Topology) shows its divisions' problems too.
    subtree: set[str] | None = None
    if scope is not None and scope.startswith("workspace:"):
        root = scope.removeprefix("workspace:")
        subtree = {root} | wsvc.descendant_map({root}, teams=True).get(root, set())

    def read() -> list[AlertOut]:
        slugs = wsvc.request_workspace_slugs(request)
        qs = (Alert.objects.filter(workspace_id__in=slugs, status=status)
              .select_related("closed_by", "handler_agent__owner", "handler_user").prefetch_related(*QUESTIONS))
        if status == Alert.DISMISSED:
            qs = qs.filter(closed_at__gte=timezone.now() - DISMISSED_WINDOW)
        roots = wsvc.tree_roots({a.workspace_id for a in qs}) if slugs else {}
        out = []
        for a in qs:
            if scope is not None and scope not in a.scopes and not (subtree and a.workspace_id in subtree):
                continue
            if status == Alert.OPEN:
                actions = _offered(a, user)
                if not actions and not (actions is not None and alerts.held_by(a, user)):
                    continue
            else:
                if not _dismiss_offered(a, user):
                    continue
                actions = []
            out.append((a, _out(request, a, user, roots.get(a.workspace_id, a.workspace_id), actions)))
        return out

    rows = {a.pk: o for a, o in wsvc.each_organisation(request, read)}  # a row in two reads is one row
    ranked = sorted(rows.values(),
                    key=lambda o: (Alert.SEVERITY_RANK[o.severity], -o.first_seen_at.timestamp(), o.id))
    return ranked


@router.get("/{id}", response=AlertOut, summary="One alert")
# the same visibility as the list; an agent also reads one handed to the person whose turn it is running
@gate("self")
def get_alert(request: HttpRequest, id: int) -> AlertOut:
    """One alert, open or closed: what happened, what to do (`body`), and in `details` what an
    assistant needs to help. When a person sends you an alert's number or link, read it here: in a turn
    they asked for, you can read an alert handed to them. Explain it in their words and give them `page`, where the
    buttons are. To press one for them, get their permission with `create_act_as_request`; an action
    with `passkey` is only ever theirs. `question` is set when a person has already been asked about it, by any
    conversation: don't ask them again, tell whoever you are talking to what was asked and since when (and where, when
    you are given `url`). One nobody answered for three days refuses no other. When you ask first, name the alert in your `set_handback`, or `hand_off_alert` if you have it. 404 if it is neither yours nor theirs."""
    person, alert = _readable(request, id)
    return _out(request, alert, person, _organisation(alert), _offered(alert, person) or [])


@router.post("/{id}/act", response=AlertOut, summary="Do one of an alert's actions")
@gate("self", kind="action")  # runs an action the alert's source offers THIS caller; re-checked on every call
def act_on_alert(request: HttpRequest, id: int, payload: AlertActIn) -> AlertOut:
    """Runs `action` if it is still offered to you. A link action is followed in
    the browser; calling this for one only records that you followed it. 404 if you cannot see the alert; 409
    `action-not-offered` if the action is not (or no longer) yours to run; 409
    `action-failed` (with the reason) if its handler refused — nothing was
    changed. An action with `passkey` is the person's own answer: 403 for any token, and in a
    browser 403 `step_up_required` until they confirm with their passkey."""
    alert = _visible(request, id)
    if any(a.id == payload.action and a.passkey for a in _offered(alert, request.user) or []):
        _confirm_person(request, alert)
    try:
        alerts.act(alert, request.user, payload.action)
    except alerts.ActionNotOffered as e:
        raise _not_offered(str(e)) from e
    except ValueError as e:  # a source's perform refusing; act rolled it back
        raise ProblemError(409, "Action failed", type_=TYPE_CONFLICT, detail=str(e),
                           members={"code": "action-failed"}) from e
    return _after(request, alert)


@router.post("/{id}/hand-off", response=AlertOut, summary="Give an alert you have to a person")
@gate("self", kind="action")  # only the own login of the agent that has it; checked again under the lock
def hand_off_alert(request: HttpRequest, id: int, payload: AlertHandOffIn) -> AlertOut:
    """For the agent that has the alert, when only a person can finish it. `what_to_do` is the one
    thing they are asked to do, for someone who does not know how canopy works (422 names the words
    to take out); they are told once. `to_email` defaults to the person the
    alert is most likely for, else your owner; they must be able to close it. 404 unless it is
    with you; 422 says why it cannot be handed to them; 409 `already-asked` when another open conversation asked
    a person about it in the last three days. A failed turn or a product's problem is
    handed on through its investigation (`hand_off_failure_investigation`)."""
    alert = _visible(request, id)
    if not alerts.held_by(alert, request.user):
        raise ProblemError(404, "Alert not found", type_=TYPE_NOT_FOUND)
    to = None
    if payload.to_email:
        to = get_user_model().objects.filter(email__iexact=payload.to_email.strip(), is_active=True).first()
        if to is None or wsvc.member_role(to, alert.workspace_id) is None:
            raise ProblemError(422, "No such member", detail=f"{payload.to_email} is not a member of "
                                                             f"{alert.workspace_id}")
    try:
        refuse_jargon(payload.what_to_do)
        refuse_relay(payload.what_to_do, alert.handler_agent)
        alerts.hand_off(alert, ask=payload.what_to_do, to=to, by=request.user,
                        session=import_string(ASKING_SESSION)(request))
    except alerts.AlreadyAsked as e:
        raise _already_asked(request, alert, e.question) from e
    except alerts.ActionNotOffered as e:
        raise _not_offered(str(e)) from e
    except ValueError as e:
        raise ProblemError(422, "Not handed off", detail=str(e)) from e
    return _after(request, alert)


def ask_about(request: HttpRequest, alert_id: int, *, session, words: str) -> None:
    """`set_handback`'s half: the caller's conversation asks its person about an alert the caller can read."""
    _, theirs = _handed_to_asker(request)
    alert = theirs.filter(pk=alert_id).first() or _visible(request, alert_id)
    try:
        alerts.ask(alert, words=words, session=session)
    except alerts.AlreadyAsked as e:
        raise _already_asked(request, alert, e.question) from e
    except alerts.ActionNotOffered as e:
        raise _not_offered(str(e)) from e


@router.post("/{id}/undismiss", response=AlertOut, summary="Put a dismissed alert back")
@gate("self", kind="action")  # anyone currently offered dismiss may undo it; nothing is sent
def undismiss_alert(request: HttpRequest, id: int) -> AlertOut:
    """Re-opens a dismissed alert. 404 if you cannot see it; 409
    `action-not-offered` unless you are offered `dismiss` on it."""
    alert = _visible(request, id)
    if alert.status != Alert.DISMISSED or not _dismiss_offered(alert, request.user):
        raise _not_offered(f"alert {alert.pk} is not dismissed, or dismiss is not offered to you")
    alerts.undismiss(alert, request.user)
    return _after(request, alert)


@router.get("/{id}/history", response=list[AlertEventOut], summary="An alert's audit trail")
# same visibility as the alert itself: a stranger gets a 404
@gate("self")
def alert_history(request: HttpRequest, id: int) -> list[AlertEventOut]:
    """Every change to the alert, oldest first (also once resolved): raised, changed, acted,
    notified, dismissed, undismissed, resolved, reopened."""
    alert = _history_visible(request, id)
    return [AlertEventOut(at=e.at, kind=e.kind, actor_email=e.actor.email if e.actor else "",
                          action_id=e.action_id, payload=e.payload)
            for e in alert.events.select_related("actor").order_by("at", "pk")]


def _confirm_person(request: HttpRequest, alert: Alert) -> None:
    if not import_string(IS_BROWSER)(request):
        raise ProblemError(
            403, "Only they can answer this", type_=TYPE_FORBIDDEN,
            detail="This answer needs the person's passkey, so an assistant can't give it. Give them this link and "
                   f"tell them which button to press: {alerts.page_url(alert)}",
            members={"error": "person_required"})
    import_string(REQUIRE_PASSKEY)(request)


def _already_asked(request: HttpRequest, alert: Alert, question: alerts.Question) -> ProblemError:
    q = _question_out(request, alert, question)
    said = f' They were asked: "{q.words}"' if q.words else ""
    where = f" Where: {q.url}" if q.url else ""
    return ProblemError(
        409, "Already asked", type_=TYPE_CONFLICT,
        detail=f"{q.agent or 'Somebody'} asked a person about alert {alert.pk} at {q.asked_at:%Y-%m-%d %H:%M} UTC and waits for the "
               f"answer, so nothing was recorded. Don't ask again: say it is already with them.{said}{where}",
        members={"code": "already-asked", "question": q.model_dump(mode="json")})


def _not_offered(detail: str) -> ProblemError:
    return ProblemError(409, "Action not offered", type_=TYPE_CONFLICT, detail=detail,
                        members={"code": "action-not-offered"})


def _after(request: HttpRequest, alert: Alert) -> AlertOut:
    """The alert as it now stands, with what the caller may still do on it."""
    alert = Alert.objects.select_related("closed_by", "handler_agent__owner", "handler_user").get(pk=alert.pk)
    return _out(request, alert, request.user, _organisation(alert), _offered(alert, request.user) or [])
