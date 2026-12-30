"""Which AWS roles need a person's approval, and the grants that hold one (`AgentAwsRoleRequest`).

The rules are `apps/agents/api_aws.py`'s module docstring. This module reads settings and the
agent's own rows only; filing and deciding the approval is `apps/approvals` (kind `agent.aws_role`,
routes `apps/approvals/api_aws_roles.py`).
"""
from __future__ import annotations

import re
from fnmatch import fnmatchcase

from django.conf import settings
from django.db.models import Q
from django.db.models.functions import Lower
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


def _rules(role: str) -> list[dict]:
    return list((getattr(settings, "CANOPY_AWS_ROLE_NEVER", {}) or {}).get(role) or [])


def never(role: str) -> list[str]:
    """What the role can never do, in the words an approver reads (`settings.CANOPY_AWS_ROLE_NEVER`)."""
    return [str(rule["what"]) for rule in _rules(role)]


def _like(value: str, patterns: list[str]) -> bool:
    return any(fnmatchcase(value.lower(), pattern.lower()) for pattern in patterns)


def _denies(deny: dict, action: str) -> bool:
    return _like(action, deny["actions"]) and not _like(action, deny.get("except", []))


#: What the AWS resources of a runner outside any fleet are called (`runner/ec2/up.sh`).
_STANDALONE = "canopy-cloud-runner"


#: One stack by its whole name, whatever its id: `stack/labs-web/*`. A name with a wildcard may be any stack's.
_ONE_STACK = re.compile(r"^(?:arn:aws:cloudformation:[^:/]*:[^:/]*:)?stack/([a-z][a-z0-9-]*)/\*$", re.IGNORECASE | re.ASCII)


def _names(on: str) -> list[str]:
    """What `on` may be known by: itself, each one of a list, a tag's value, each part of an ARN or path from there
    to its end, and, for a runner's machine named by its instance id, by the name canopy shows for it or by its
    fleet's, the name its AWS resources carry."""
    from apps.harness.models import Runner, RunnerFleet  # noqa: PLC0415 — harness imports this app's models

    names: list[str] = []
    for one in re.split(r"[\s,;()\[\]{}<>'\"`]+", on.lower()):
        names += [one, *(one[m.end():] for m in re.finditer(r"[:/=]", one))]
        names += _ONE_STACK.findall(one)
    names = [name for name in names if name]
    machines = (Runner.objects.filter(kind=Runner.CLOUD).exclude(status=Runner.RETIRED)
                .annotate(low=Lower("name")).filter(Q(instance_id__in=names) | Q(low__in=names)))
    groups = {group or _STANDALONE for group in machines.values_list("fleet__group_name", flat=True)}
    groups |= set(RunnerFleet.objects.annotate(low=Lower("name")).filter(low__in=names)
                  .values_list("group_name", flat=True))
    return [*names, *(group.lower() for group in groups)]


def _names_nothing(action: str, on: str) -> bool:
    """Is `on` empty, everything (`*`, `instance/*`), or only words (`a fleet machine`)? For a
    CloudFormation action one stack with any id (`stack/labs-web/*`) is something, unless anything beside it is not: its name is then what the denies are read against."""
    words = [word for word in re.split(r"[\s,;()\[\]{}<>'\"`]+", on) if word]
    return (all(re.search(r"(?:^|[:/=])[*?]+$", word) for word in words)
            and not (words and action.lower().startswith("cloudformation:")
                     and all(_ONE_STACK.search(word) for word in words))
            or len(words) > 1 and not any(re.search(r"[\d:/=_.-]", word) for word in words))


def needs_a_target(role: str, actions: list[tuple[str, str]]) -> str | None:
    """The first of `actions` that names nothing to act on, where the role can take it on some things and never on
    others: nobody can tell before an approval whether it would work."""
    return next((action for action, on in actions if _names_nothing(action, on) for rule in _rules(role)
                 for deny in rule["denies"] if ("on" in deny or "only_on" in deny) and _denies(deny, action)), None)


def refused(role: str, actions: list[tuple[str, str]]) -> tuple[str, dict] | None:
    """The first of `actions` (an AWS action, and what on or "") that `role` can never take, with the rule that says
    so. Only what the declaration settles: for an action that depends on its target and is given none, ask
    `needs_a_target`."""
    for action, on in actions:
        names = None
        for rule in _rules(role):
            for deny in rule["denies"]:
                if not _denies(deny, action):
                    continue
                if "on" in deny or "only_on" in deny:
                    if _names_nothing(action, on):
                        continue
                    if "only_on" in deny:              # each one of a list, whatever is said around its name
                        if all(any(_like(each, deny["only_on"]) for each in _names(one))
                               for one in re.split(r"[,;]", on) if one.strip()):
                            continue
                    else:
                        names = _names(on) if names is None else names
                        if not any(_like(each, deny["on"]) for each in names):
                            continue
                return action + (f" on {on.strip()}" if on.strip() else ""), rule
    return None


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


#: STS's shortest session: a custodial grant with less left than this vends nothing.
MIN_SESSION_SECONDS = 900


def live_grants(agent, role: str, asker: Asker, delivery: str = AgentAwsRoleRequest.CUSTODIAL,
                now=None) -> list[AgentAwsRoleRequest]:
    """The approved, unrevoked grants for `role` live now that are `asker`'s (`aws_askers`), the one that ends last
    first: never another conversation's of the same agent. Of one `delivery`: a sealed grant is never vended by
    canopy-web's task role."""
    mine = asker.rows()
    if mine is None:
        return []
    return list(AgentAwsRoleRequest.objects.filter(mine, agent=agent, role=role, status=AgentAwsRoleRequest.APPROVED,
                                                   delivery=delivery, revoked_at__isnull=True,
                                                   expires_at__gt=now or timezone.now())
                .order_by("-expires_at"))


def _has_keys(grant: AgentAwsRoleRequest, now) -> bool:
    """Would `grant` give keys now?"""
    if grant.delivery == grant.SEALED:
        return bool(grant.sealed_session and grant.sealed_session_expires_at and grant.sealed_session_expires_at > now)
    return (grant.expires_at - now).total_seconds() >= MIN_SESSION_SECONDS


def live_grant(agent, role: str, asker: Asker, delivery: str = AgentAwsRoleRequest.CUSTODIAL,
               now=None, only: int | None = None) -> AgentAwsRoleRequest | None:
    """The ONE grant keys for `role` come from now; grants are never added together. With `only`, that grant or
    none. Else the whole-role grant that ends last, which allows whatever any other does; else, of those held to
    named actions, the one approved last, since that is the work now being done. One that has keys to give comes
    before one that has none."""
    now = now or timezone.now()
    grants = live_grants(agent, role, asker, delivery, now)
    if only is not None:
        return next((each for each in grants if each.pk == only), None)
    held = sorted((each for each in grants if each.limits), key=lambda each: (each.approved_at, each.pk), reverse=True)
    choices = [each for each in grants if not each.limits][:1] + held
    return next((each for each in choices if _has_keys(each, now)), choices[0] if choices else None)


def needs_approval(agent, role: str, *, ending: bool = False, only: int | None = None) -> ProblemError:
    """The 403 for a fenced role this caller holds no live grant for, saying how to ask."""
    request_with = f"POST /api/agents/{agent.slug}/aws-role-requests"
    return ProblemError(
        403, "This AWS role needs a person's approval",
        detail=(f"{agent.slug} holds no live grant" + (f" #{only}" if only is not None else "") + f" for {role} in this conversation"
                + (" (the grant ends in under 15 minutes)" if ending else "")
                + f". A grant answers only the conversation that asked for it. Ask with {request_with} "
                f"{{role, reason, minutes, actions}} (canopy aws request --role {role} --action <service:Action=ARN> "
                f"--reason ...); an owner of "
                f"{agent.workspace_id} approves it with a passkey."),
        members={"error": "approval_required", "request_with": request_with})
