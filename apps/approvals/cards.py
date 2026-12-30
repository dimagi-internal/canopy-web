"""The card: everything a person needs to decide a request, in one place.

One renderer, so the page, the Slack message, the push, the email, the alert and the API all say
the same thing. The preview (`plan`, `title`, `summary`) is the server's rendering of the typed
params; the requester's own words (`reason`, `evidence`) are kept apart and labelled as theirs.
"""
from __future__ import annotations

from apps.canopy_sessions.access import can_read
from apps.workspaces.links import base_url, scoped_path, scoped_path_or_none, scoped_url

from . import kinds
from .authority import is_agents_login, may_approve, why_not_you
from .kinds.agent_work_request import IN_CONVERSATION_VIA
from .models import ApprovalDelivery, ApprovalRequest

_VIA = {"slack": "Slack", "web": "the web", "email": "email", "push": "a notification",
        "alert": "an alert", "api": "the API"}


def url(req: ApprovalRequest) -> str:
    """The request's page: under its workspace, or — a personal kind's, which its one person may not
    be a member of — `/approvals/<id>`, about them rather than a workspace."""
    if kinds.is_personal(req.kind):
        return f"/approvals/{req.pk}"
    return scoped_path(req.workspace_id, f"/approvals/{req.pk}")


def page_url(req: ApprovalRequest) -> str:
    """`url`, absolute: what a Slack message, an email or an agent's reply links to."""
    if kinds.is_personal(req.kind):
        return f"{base_url()}{url(req)}"
    return scoped_url(req.workspace_id, f"/approvals/{req.pk}")


#: The words every channel uses for the one way to approve a kind with `Kind.step_up`.
STEP_UP_APPROVE = "Open in canopy to approve (passkey)"


def who(user) -> str:
    if user is None:
        return "someone"
    return (user.get_full_name() or "").strip() or user.email or user.get_username()


def requested_by(req: ApprovalRequest) -> str:
    if req.requested_by_agent_id:
        return req.requested_by_agent.display_name
    return who(req.requested_by_user) if req.requested_by_user_id else ""


def session_url(req: ApprovalRequest, viewer) -> str:
    """The session `req` was filed from, for a viewer who may read it; "" otherwise."""
    if viewer is None or req.session_id is None or not can_read(viewer, req.session):
        return ""
    return scoped_path_or_none(req.session.workspace_id, f"/sessions/{req.session_id}") or ""


def lapsed_why(req: ApprovalRequest) -> str:
    """Why canopy closed `req` before its time ran out (`Kind.lapsed`); "" when it did not."""
    return str((req.result or {}).get("lapsed") or "") if req.status == ApprovalRequest.EXPIRED else ""


def outcome_line(req: ApprovalRequest) -> str:
    """One plain sentence for a request that is no longer pending."""
    by, via = who(req.decided_by), _VIA.get(req.via, req.via)
    where = f" via {via}" if via else ""
    why = lapsed_why(req)
    if req.status == ApprovalRequest.DONE and req.via == IN_CONVERSATION_VIA:
        said = (f"Started from {by}'s conversation with {requested_by(req)}, without a passkey, because {by} lets "
                "these two agents do that.")
    else:
        said = f"Approved by {by}{where} and done."
    if (req.result or {}).get("stopped_at"):
        said += f" {by} has since stopped it."
    return {
        ApprovalRequest.DONE: said,
        ApprovalRequest.FAILED: f"Approved by {by}{where}, but it could not be done: {req.error}",
        ApprovalRequest.DECLINED: f"Declined by {by}{where}.",
        ApprovalRequest.CANCELLED: "Withdrawn before anyone decided it.",
        ApprovalRequest.EXPIRED: (f"Closed before anyone decided it, because {why.rstrip('.')}." if why
                                  else "Expired without a decision."),
    }.get(req.status, "Waiting for a decision.")


def _replaces(kind, params, viewer) -> dict | None:
    """The card's `replaces`: the earlier request (`Kind.replaces`), and who approved it when."""
    found = kind.replaces(params)
    if found is None:
        return None
    prior = found["request"]
    return {"url": url(prior), "status": prior.status, "names": found["names"],
            "at": prior.decided_at or prior.created_at, "by": who(prior.decided_by) if prior.decided_by_id else "",
            "by_you": viewer is not None and prior.decided_by_id == viewer.pk}


def build(req: ApprovalRequest, *, viewer=None) -> dict:
    """The card as a dict matching `ApprovalCardOut`. `viewer` fills `can_decide` and
    `session_url`.

    `step_up` says approving needs a passkey in a browser: every channel then offers a link to the
    request's page (`STEP_UP_APPROVE`) where it would offer Approve, and keeps Decline, which needs none."""
    try:
        kind, params = kinds.parse(req.kind, req.params)
        label, needs, step_up = kind.label, kind.needs, kind.step_up
        choices = [{"value": v, "label": lbl} for v, lbl in kind.choices(params)] if req.is_pending else []
        client_step = kind.client_step(params)
        replaces = _replaces(kind, params, viewer)
    except kinds.KindError:
        label, needs, step_up, choices, client_step, replaces = req.kind, "", False, [], None, None
    sent = {}
    for d in req.deliveries.select_related("user"):
        sent.setdefault(who(d.user), set()).add(d.channel)
    decided = None
    if not req.is_pending:
        decided = {"by": who(req.decided_by) if req.decided_by_id else "", "via": req.via, "at": req.decided_at,
                   "comment": req.comment}
    return {
        "id": req.pk, "key": req.key, "kind": req.kind, "kind_label": label, "needs": needs,
        "title": req.title, "summary": req.summary, "status": req.status, "workspace": req.workspace_id,
        "url": url(req), "page_url": page_url(req), "step_up": step_up, "choices": choices,
        "client_step": client_step, "replaces": replaces,
        "requested_by": requested_by(req), "session_url": session_url(req, viewer), "reason": req.reason, "evidence": req.evidence,
        "plan": req.plan, "if_declined": req.if_declined, "source_url": req.source_url,
        "created_at": req.created_at, "expires_at": req.expires_at,
        "sent_to": [f"{name} ({', '.join(sorted(ch))})" for name, ch in sorted(sent.items())],
        "decided": decided, "outcome": outcome_line(req), "result": req.result, "error": req.error,
        "can_decide": bool(req.is_pending and viewer is not None and may_approve(req, viewer)
                           and not is_agents_login(viewer)),
        "why_not": why_not_you(req, viewer) if req.is_pending and viewer is not None else "",
        "history": [{"kind": e.kind, "by": who(e.actor) if e.actor_id else "", "at": e.at}
                    for e in req.events.select_related("actor")],
    }


CHANNELS = ApprovalDelivery.CHANNELS
