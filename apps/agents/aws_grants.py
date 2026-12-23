"""Which AWS roles need a person's approval, and the grants that hold one (`AgentAwsRoleRequest`).

The rules are `apps/agents/api_aws.py`'s module docstring. This module reads settings and the
agent's own rows only; filing and deciding the approval is `apps/approvals` (kind `agent.aws_role`,
routes `apps/approvals/api_aws_roles.py`).
"""
from __future__ import annotations

from django.conf import settings
from django.utils import timezone

from apps.api.errors import ProblemError

from .aws_askers import Asker
from .models import AgentAwsRoleRequest

#: The approval's statuses, as the request's own once the approval closed without a yes.
_CLOSED_AS = {"declined": AgentAwsRoleRequest.DECLINED, "cancelled": AgentAwsRoleRequest.CANCELLED,
              "expired": AgentAwsRoleRequest.EXPIRED, "failed": AgentAwsRoleRequest.CANCELLED}


def roles() -> dict[str, str]:
    """Every role canopy-web vends: name -> ARN."""
    return dict(getattr(settings, "CANOPY_AWS_ROLES", {}) or {})


def standing(role: str) -> list[str] | None:
    """The agents that get `role` with no approval, or None when the role is not fenced."""
    only = (getattr(settings, "CANOPY_AWS_ROLE_AGENTS", {}) or {}).get(role)
    return None if only is None else list(only)


def is_fenced(role: str) -> bool:
    return standing(role) is not None


def sealed_only(role: str) -> bool:
    """Is `role` delivered only sealed (`settings.CANOPY_AWS_SEALED_ONLY_ROLES`)? canopy-web's own
    task role cannot assume it, so it is never vended custodially, to a standing agent or under a grant."""
    return role in (getattr(settings, "CANOPY_AWS_SEALED_ONLY_ROLES", None) or [])


def summary(role: str) -> str:
    """What the role can do, in one line (`settings.CANOPY_AWS_ROLE_SUMMARIES`)."""
    return str((getattr(settings, "CANOPY_AWS_ROLE_SUMMARIES", {}) or {}).get(role) or "").strip()


def settle(row: AgentAwsRoleRequest, now=None) -> AgentAwsRoleRequest:
    """Bring `row.status` up to date: a pending request whose approval closed without a yes takes
    the approval's outcome, and an approved grant past its end is expired."""
    now = now or timezone.now()
    new = row.status
    if row.status == row.PENDING and row.approval_id is not None:
        new = _CLOSED_AS.get(row.approval.status, row.status)
    elif row.status == row.APPROVED and row.expires_at is not None and row.expires_at <= now:
        new = row.EXPIRED
    if new != row.status:
        row.status = new
        row.save(update_fields=["status"])
    return row


def live_grant(agent, role: str, asker: Asker, delivery: str = AgentAwsRoleRequest.CUSTODIAL,
               now=None) -> AgentAwsRoleRequest | None:
    """The approved, unrevoked grant for `role` that ends last, live now, among those that are `asker`'s
    (`aws_askers`): never another conversation's of the same agent. Of one `delivery`: a sealed grant is never
    vended by canopy-web's task role."""
    mine = asker.rows()
    if mine is None:
        return None
    return (AgentAwsRoleRequest.objects.filter(mine, agent=agent, role=role, status=AgentAwsRoleRequest.APPROVED,
                                               delivery=delivery, revoked_at__isnull=True,
                                               expires_at__gt=now or timezone.now())
            .order_by("-expires_at").first())


def needs_approval(agent, role: str, *, ending: bool = False) -> ProblemError:
    """The 403 for a fenced role this caller holds no live grant for, saying how to ask."""
    request_with = f"POST /api/agents/{agent.slug}/aws-role-requests"
    return ProblemError(
        403, "This AWS role needs a person's approval",
        detail=(f"{agent.slug} holds no live grant for {role} in this conversation"
                + (" (the grant ends in under 15 minutes)" if ending else "")
                + f". A grant answers only the conversation that asked for it. Ask with {request_with} "
                f"{{role, reason, minutes}} (canopy aws request --role {role} --reason ...); an owner of "
                f"{agent.workspace_id} approves it with a passkey."),
        members={"error": "approval_required", "request_with": request_with})
