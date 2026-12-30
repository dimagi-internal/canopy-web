"""`POST /api/agents/{slug}/aws-credentials` — at most an hour of a NAMED AWS role, as the agent.

Why. An agent turn that needs labs telemetry (CloudWatch metrics, alarm history, ECS
service state) would otherwise need the `labs` SSO profile: AdministratorAccess, renewed by a
person approving a device code on their phone (`canopy aws login`). A turn on a laptop
or a cloud runner asks canopy-web instead, for a role that can do one bounded thing. What
each role can do is one line in `settings.CANOPY_AWS_ROLE_SUMMARIES`, the line an approver
reads: `labs-read` (alias `labs-observe`) is `labs-jj-observe-readonly` (connect-labs
`infra/labs-observe-readonly.yml`): AWS ReadOnlyAccess (raw logs, objects, task definitions,
CloudTrail) with denies on secret values, KMS decrypt and exec; `labs-readwrite` is
`labs-jj-agent-readwrite` (`infra/labs-agent-readwrite.yml`): AdministratorAccess minus
guardrails (no org/SSO/IAM-user changes, no edits to the access roles, no audit tampering,
production database and backups not deletable); `labs-config` is `labs-jj-agent-config`
(`infra/labs-agent-config.yml`): create and update the labs app secrets named `labs-jj-app-*`,
never read a value, no deletes, no IAM.

How. canopy-web's own task role (`canopy-web-task-role`) calls `sts:AssumeRole` on the
role, stamping the agent onto the session — `SourceIdentity=canopy-agent-<slug>` (sticky,
so CloudTrail names the agent on every call made with these keys) and session tags
`agent`, `caller`. The response is exactly the AWS CLI's `credential_process` shape, so
`canopy aws credentials --role labs-read` prints it unchanged.

Which roles. Only the names in `settings.CANOPY_AWS_ROLES` (name -> role ARN). A name
not there is a 404: this is not a general assume-role service, and adding a role is a
settings change a person reviews. The role's own trust policy must also name
canopy-web-task-role, so canopy-web cannot vend a role its owner did not agree to.

Fenced roles are requested when needed and approved by a person. A role named in
`settings.CANOPY_AWS_ROLE_AGENTS` is fenced, and every role is. The agents listed beside a
role get it with no approval (labs-read: the devops agents, Ada and Hal; the write roles: none);
any other agent gets it only while it holds a LIVE GRANT (`AgentAwsRoleRequest`,
`apps/agents/aws_grants.py`). A grant belongs to the ONE conversation that asked for it, not to the agent:
another conversation of the same agent is refused and asks for its own. `apps/agents/aws_askers.py` says how the
conversation is known, and what a caller with none gets:

1. The agent (its own login or turn, or a member who may work it) asks:
   `POST /api/agents/{slug}/aws-role-requests {role, reason, minutes, actions}` (15 to 480 minutes,
   default 60; `apps/approvals/api_aws_roles.py`, `canopy aws request`). An agent standing for
   the role is refused there, since it needs no approval; so is one whose named `actions` the role
   can never take (`settings.CANOPY_AWS_ROLE_NEVER`). When it names its AWS `actions`, every set of keys
   made under the grant carries an STS session policy that refuses every other call (`aws_limits.py`); when it
   names none the keys carry the whole role. Two grants of one conversation are never added together: which one
   answers is `aws_grants.live_grant`.
2. That files an approval of kind `agent.aws_role` (`apps/approvals/kinds/agent_aws_role.py`,
   `step_up`): its preview names the agent, the role and its ARN, the role's summary line and
   the duration, beside the reason as the requester's own words. It waits 24 hours.
3. An OWNER of the agent's workspace or a canopy SUPERUSER approves it on the approval's page,
   with a passkey. Never an agent — not the one asking, not another — and an agent's own admins
   are not enough: these are AWS account rights. Approving makes the grant, which ends `minutes`
   after the approval (`expires_at`).
4. Here, a fenced role is vended to a non-listed agent only under a live grant, and the STS
   session lasts the grant's remaining time, at most an hour (STS's limit for a chained role)
   and never past the grant. Under 15 minutes left (STS's shortest session) counts as no grant.
   Without one the answer is 403 with
   `{"error": "approval_required", "request_with": "POST /api/agents/<slug>/aws-role-requests"}`.
5. `DELETE /api/agents/{slug}/aws-role-requests/{id}` ends a grant at once — by the conversation
   that holds it (an agent that has finished hands it back), the person who approved it, a workspace
   owner or a superuser — or withdraws a pending request (whoever asked, an owner or a superuser).
   Keys already handed out last until their own expiry.

A cloud machine's box broker (`runner/ec2/aws_broker.py`) vends labs-read too, only to a standing agent
that has a runner of its own there (the kernel says which agent asks); never a write role, because
it cannot honour an approval.

Sealed only (`settings.CANOPY_AWS_SEALED_ONLY_ROLES`: labs-readwrite, labs-config). canopy-web's
task role cannot assume these (their trust does not name it), so this route refuses them with 403
`sealed_only`, for a standing agent too; they reach an agent only sealed, below.

Sealed delivery (`aws_sealed.py`) runs beside this route: a grant filed `delivery: sealed` is never
vended here (`aws_grants.live_grant` reads custodial grants only); its session is made in the
approver's browser with the role's own key and reaches the agent sealed to its machines
(`POST /api/agents/{slug}/aws-credentials/sealed`). Retiring this route: `docs/runbooks/aws-sealed-keys.md`.

Who. The agent's own canopy login (what a turn and a laptop agent session hold), or a
member who may work the agent (`agent.work`), with a TOKEN: a browser session is refused,
because these keys belong in a CLI's credential cache, never on a page. Never an MCP
tool (`apps/mcp/api_tools.EXCLUDED`): a tool result would put the keys in a model's
context.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import HttpError
from pydantic import Field

from apps.api.auth import session_auth
from apps.api.errors import ProblemError
from apps.api.route_gates import gate
from apps.events import services as events
from apps.passkeys import stepup

from . import aws_askers, aws_grants, aws_limits, aws_sealed
from .models import AgentAwsRoleRequest
from .gates import agent_for_work

logger = logging.getLogger(__name__)

router = Router(auth=session_auth, tags=["agents"])

#: The event log's source for each issue: one row per set of keys handed out.
EVENT_SOURCE = "agents.aws"
#: STS's own limit for a role-chained session, and the role's MaxSessionDuration.
SESSION_SECONDS = 3600
MIN_SESSION_SECONDS = aws_grants.MIN_SESSION_SECONDS


class AwsCredentialsIn(Schema):
    role: str
    grant: int | None = Field(default=None, description="Only this grant's keys (a request's id), when you hold several "
                                                        "for the role; 403 when it is not a live grant of yours. A role "
                                                        "you stand for needs no grant and ignores it.")


class AwsCredentialsOut(Schema):
    """The AWS CLI's `credential_process` output, version 1."""

    Version: int = 1
    AccessKeyId: str
    SecretAccessKey: str
    SessionToken: str
    Expiration: str
    #: Not part of the credential_process contract (the CLI ignores extra keys);
    #: says which role these keys are, for a person reading `canopy aws credentials`.
    RoleArn: str
    #: The grant these keys came under, null for a role the agent stands for. The CLI keeps only the latter on
    #: disk: the cache is one agent's, and a grant is one conversation's.
    grant: int | None = None
    #: The only calls these keys can make, in words; empty when they carry the whole role.
    limits: list[str] = []


def sts_client():
    """The one seam tests replace. canopy-web's task role is the caller."""
    import boto3  # noqa: PLC0415 — boto3 is heavy; tests replace this seam and never import it

    return boto3.client("sts", region_name=getattr(settings, "CANOPY_AWS_STS_REGION", "us-east-1"))


@router.post("/{slug}/aws-credentials", response=AwsCredentialsOut,
             summary="At most an hour of a named AWS role, as this agent")
# the agent's own login, or agent.work — with a token; a browser session is refused
@gate("agent.work", "agent-login", kind="ephemeral-credential",
      step_up="token callers only: a browser session is refused, the keys go to a CLI's cache")
def agent_aws_credentials(request: HttpRequest, slug: str, payload: AwsCredentialsIn) -> AwsCredentialsOut:
    """Short-lived AWS keys for ONE role named in canopy-web's settings (`labs-read` = read-only,
    `labs-readwrite` = admin minus guardrails, `labs-config` = app secrets; all fenced), with
    the agent stamped on the session (`SourceIdentity=canopy-agent-<slug>`). A fenced role goes to
    the agents listed for it, and to another agent only while it holds a live grant a person
    approved for THIS conversation (`POST /api/agents/{slug}/aws-role-requests`), for at most the grant's remaining time.
    404 for a role name canopy-web does not vend; 403 for a browser session, or `approval_required`
    (with `request_with`) for a fenced role and no live grant; 502 when AWS refused."""
    agent = agent_for_work(request, slug, allow_own_login=True,
                           forbidden=f"AWS credentials for {slug} need the editor role or above, "
                                     "or the agent's own login")
    if stepup.is_browser(request):
        raise ProblemError(403, "A token is required",
                           detail="AWS keys are only handed to a CLI (canopy aws credentials), "
                                  "never to a browser session")
    roles = dict(getattr(settings, "CANOPY_AWS_ROLES", {}) or {})
    role_arn = roles.get(payload.role)
    if not role_arn:
        raise HttpError(404, f"canopy does not vend an AWS role named '{payload.role}'"
                             + (f" (it vends: {', '.join(sorted(roles))})" if roles else ""))
    if aws_grants.sealed_only(payload.role):
        raise ProblemError(
            403, "This AWS role is delivered sealed only",
            detail=(f"canopy-web cannot assume {payload.role} itself. Its keys come sealed to this agent's "
                    f"machines: canopy aws credentials --role {payload.role} reads them "
                    f"(POST /api/agents/{agent.slug}/aws-credentials/sealed), after a sealed grant a person "
                    f"approved (canopy aws request --role {payload.role} --reason ...)."),
            members={"error": "sealed_only",
                     "request_with": f"POST /api/agents/{agent.slug}/aws-role-requests"})
    duration, grant = SESSION_SECONDS, None
    only = aws_grants.standing(payload.role)
    if only is not None and agent.slug not in only:
        grant = aws_grants.live_grant(agent, payload.role, aws_askers.of_request(request), only=payload.grant)
        left = int((grant.expires_at - timezone.now()).total_seconds()) if grant else 0
        if left < MIN_SESSION_SECONDS:
            raise aws_grants.needs_approval(agent, payload.role, ending=grant is not None, only=payload.grant)
        duration = min(SESSION_SECONDS, left)
    caller = "agent-login" if agent.is_own_login(request.user) else f"user-{request.user.pk}"
    stamp = aws_sealed.sts_request(agent, payload.role, grant=grant, caller=caller, seconds=duration,
                                   delivery=AgentAwsRoleRequest.CUSTODIAL)
    try:
        out = sts_client().assume_role(
            RoleArn=role_arn, RoleSessionName=stamp["role_session_name"], DurationSeconds=duration,
            SourceIdentity=stamp["source_identity"], Tags=stamp["tags"],
            **({"Policy": stamp["policy"]} if "policy" in stamp else {}))
    except Exception as exc:  # noqa: BLE001 — botocore's errors; the message is safe to show
        # Never asked again without the policy: keys wider than the approver read are worse than none.
        too_much = "policy" in stamp and any(code in str(exc) for code in ("PackedPolicyTooLarge", "MalformedPolicyDocument"))
        logger.warning("aws-credentials: assume_role %s for %s failed: %s", role_arn, agent.slug, exc)
        raise ProblemError(502, "AWS refused the role",
                           detail=f"sts:AssumeRole on {role_arn} failed: {str(exc)[:300]}"
                                  + (". AWS could not take the limits this grant was approved with, so no keys were made: "
                                     "ask again for fewer actions or shorter ARNs" if too_much else "")) from exc
    creds = out["Credentials"]
    expiration = creds["Expiration"]
    if isinstance(expiration, dt.datetime):
        expiration = expiration.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        # No key: each issue is its own row, and `events.keep` (apps/agents/apps.py) keeps it.
        events.record(
            [{
                "source": EVENT_SOURCE,
                "kind": "agent.aws.issued",
                "level": "info",
                "summary": f"{agent.slug}: {duration // 60} minutes of AWS role {payload.role}"
                           + (f" (grant {grant.pk})" if grant else ""),
                "payload": {"agent": agent.slug, "role": payload.role, "role_arn": role_arn,
                            "caller": caller, "expires": str(expiration), "seconds": duration,
                            "grant": grant.pk if grant else None,
                            "only": [each["action"] for each in grant.limits] if grant else []},
            }],
            workspace=agent.workspace,
        )
    except Exception:  # noqa: BLE001 — an audit hiccup must not deny the keys
        logger.exception("aws keys for agent %s were handed out with no audit record", agent.slug)
    return AwsCredentialsOut(AccessKeyId=creds["AccessKeyId"], SecretAccessKey=creds["SecretAccessKey"],
                             SessionToken=creds["SessionToken"], Expiration=str(expiration),
                             RoleArn=role_arn, grant=grant.pk if grant else None,
                             limits=[aws_limits.says(each) for each in grant.limits] if grant else [])
