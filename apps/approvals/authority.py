"""Who holds the authority a request needs — asked of the kind, never of the requester."""
from __future__ import annotations

import copy

from django.contrib.auth import get_user_model
from django.db.models import Q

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


def as_if_open(user):
    """A copy of `user`, whose account is closed, to be judged as if it were not: some kinds refuse a closed account
    themselves. Only to say why. A copy, because `user` may be shared with whatever else reads this request's people."""
    judged = copy.copy(user)
    judged.is_active = True
    return judged


def _closed_accounts(email: str) -> list:
    """The closed accounts `email` is a main or confirmed address of."""
    if not email:
        return []
    return [as_if_open(u) for u in get_user_model().objects.filter(
        Q(email__iexact=email) | Q(emailaddress__email__iexact=email, emailaddress__verified=True),
        is_active=False).exclude(pk__in=Agent.objects.filter(user__isnull=False).values("user_id")).distinct()]


def is_agents_login(user) -> bool:
    """Whether `user` is an agent's own login, which decides nothing, whatever it administers."""
    return Agent.objects.filter(user_id=getattr(user, "pk", None)).exists()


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
    if user.is_authenticated and is_agents_login(user):
        return "you are signed in as an agent, and only a person approves"
    if may_approve(req, user):
        return ""
    try:
        k, p = kinds.parse(req.kind, req.params)
        d = k.describe(p)
    except kinds.KindError:
        return "it is no longer valid"
    about = (d.about_email and (getattr(user, "email", "") or "").lower() == d.about_email.lower()
             and k.could_otherwise(user, p, d))
    return ((about and k.own_request(p, d, to_them=True)) or k.lacks(user, p, d, to_them=True)
            or f"{k.label.lower()} needs {k.needs}")


def approvers_of(req: ApprovalRequest) -> list:
    k, p = kinds.parse(req.kind, req.params)
    return k.approvers(p, k.describe(p))
