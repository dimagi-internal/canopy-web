"""Who holds the authority a request needs — asked of the kind, never of the requester."""
from __future__ import annotations

from django.contrib.auth import get_user_model

from apps.agents.models import Agent

from . import kinds
from .models import ApprovalRequest


def may_approve(req: ApprovalRequest, user) -> bool:
    """Whether `user` holds the authority this request's kind needs, right now."""
    if not getattr(user, "is_authenticated", False):
        return False
    try:
        k, p = kinds.parse(req.kind, req.params)
        return bool(k.may_approve(user, p, k.describe(p)))
    except kinds.KindError:
        return False


#: Said only of somebody who would hold the authority, so filing tells nobody which other addresses had an account.
CLOSED = "their canopy account is closed"


def _closed_accounts(email: str) -> list:
    return list(get_user_model().objects.filter(email__iexact=email, is_active=False)) if email else []


def why_not_them(k, p, d, email: str) -> str:
    """For whoever files a request to `email`: why that person can't approve it."""
    email = kinds.account_email(email)
    user = kinds.user_by_email(email)
    if user is not None and Agent.objects.filter(user=user).exists():
        return "it is an agent's login, and only a person approves"
    if user is None:
        return CLOSED if any(k.could_otherwise(u, p, d) for u in _closed_accounts(email)) else k.needs
    about = d.about_email and email == d.about_email.lower() and k.could_otherwise(user, p, d)
    return (about and k.own_request(p, d)) or k.lacks(user, p, d) or k.needs


def why_not_you(req: ApprovalRequest, user) -> str:
    """For the person looking at a request they can't decide: why, as a clause. "" when they can."""
    if may_approve(req, user):
        return ""
    try:
        k, p = kinds.parse(req.kind, req.params)
        d = k.describe(p)
    except kinds.KindError:
        return "it is no longer valid"
    if user.is_authenticated and Agent.objects.filter(user=user).exists():
        return "you are signed in as an agent, and only a person approves"
    about = (d.about_email and (getattr(user, "email", "") or "").lower() == d.about_email.lower()
             and k.could_otherwise(user, p, d))
    return ((about and k.own_request(p, d, to_them=True)) or k.lacks(user, p, d, to_them=True)
            or f"{k.label.lower()} needs {k.needs}")


def approvers_of(req: ApprovalRequest) -> list:
    k, p = kinds.parse(req.kind, req.params)
    return k.approvers(p, k.describe(p))
