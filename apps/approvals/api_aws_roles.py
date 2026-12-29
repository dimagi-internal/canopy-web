"""`/api/agents/{slug}/aws-role-requests` — an agent asks for a fenced AWS role; a person approves it.

The rules are `apps/agents/api_aws.py`'s module docstring. Asking files an approval of kind
`agent.aws_role` (`kinds/agent_aws_role.py`), approved on its page with a passkey by an owner of the
agent's workspace or a canopy superuser. The approved request is the grant `aws-credentials` reads.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status
from ninja.errors import HttpError
from pydantic import Field

from apps.agents import aws_askers, aws_grants, aws_limits, aws_sealed
from apps.agents.gates import agent_for_read, agent_for_work
from apps.agents.models import AgentAwsRoleRequest
from apps.api.auth import session_auth
from apps.api.errors import ProblemError, refusals
from apps.api.route_gates import gate
from apps.common.schemas import StrictModel
from apps.passkeys import stepup
from apps.workspaces import permissions as perms

from . import cards, services
from .asker import tell_new_keys_safely
from .kinds.agent_aws_role import SLUG, is_agent_login, session_url

router = Router(auth=session_auth, tags=["agents"])

#: How long a request waits for a decision before it expires undecided.
PENDING_HOURS = 24
LIST_MAX = 50


class AwsActionIn(StrictModel):
    action: str = Field(max_length=128, pattern=r"^[A-Za-z0-9-]+:[A-Za-z0-9]+$",
                        description="One AWS action by its exact name, e.g. `ssm:SendCommand`.")
    on: str = Field(default="", max_length=2048,
                    description="What on. Give its full ARN (several with commas), or an EC2 instance id: AWS then refuses "
                                "the action on anything else. A name (`labs-jj-web`) or nothing limits only the action, "
                                "which may then be used on anything, and the approver reads that.")


class AwsRoleRequestIn(StrictModel):
    role: str = Field(max_length=64, description="A fenced role canopy-web vends, e.g. `labs-readwrite`.")
    reason: str = Field(min_length=1, max_length=2000,
                        description="Why the agent needs it now, in your own words. Shown to the approver as yours.")
    minutes: int = Field(default=AgentAwsRoleRequest.DEFAULT_MINUTES, ge=AgentAwsRoleRequest.MIN_MINUTES,
                         le=AgentAwsRoleRequest.MAX_MINUTES,
                         description="How long the grant lasts once approved (15 to 480; default 60).")
    delivery: Literal["custodial", "sealed"] = Field(
        default="custodial", description="`sealed`: the approver's browser makes the keys from the role's sealed "
                                         "key and seals them to this agent's machines, so canopy-web never holds "
                                         "them (`POST aws-credentials/sealed`); needs the role's sealed key.")
    long_running: bool = Field(
        default=False, description="True only when one step of the work runs past an hour: each set of keys then lasts "
                                   "up to 2 hours instead of 1. The approver is told. Sealed delivery only.")
    actions: list[AwsActionIn] = Field(
        default_factory=list, max_length=50,
        description="The AWS actions you will call, and on what. They LIMIT the keys: AWS refuses every call not listed, "
                    "reads included, until a new request naming it is approved. So list every call the work makes "
                    "(`ssm:SendCommand` on one server's ARN, and `ssm:GetCommandInvocation` to read its output). With "
                    "none the keys carry the whole role. One this role can never take is refused before anybody is asked.")
    stack_has_role: bool = Field(
        default=False, description="Say true only when the CloudFormation stack you will change has its own service role. "
                                   "The approver then reads that CloudFormation acts with that role, which your limits "
                                   "do not hold. Without one it uses your keys for every change, so naming only "
                                   "cloudformation actions is refused (`stack_needs_more`).")
    advise_first: bool = Field(
        default=False, description="True: when the named calls usually need something you did not list (`iam:PassRole`, a KMS "
                                   "key), answer 422 `also_needs` instead of asking anybody. Add it, or ask again without "
                                   "this. Otherwise the answer's `also_needs` says it.")


class AwsLimitOut(StrictModel):
    """One AWS action a request's keys may call, and on what."""

    action: str
    #: What the request said it is for.
    on: str = ""
    #: The resources the session policy allows it on: ARNs, or `*` for anything.
    resources: list[str]
    #: Held to the ARNs given. False: allowed on anything, whatever `on` says.
    exact: bool
    #: The same in words, as the approver reads it.
    says: str


class AwsRoleRequestOut(StrictModel):
    id: int
    agent: str
    role: str
    reason: str
    minutes: int
    status: str = Field(description="pending | approved | declined | cancelled | expired | revoked")
    delivery: str = "custodial"
    #: Asked for as long-running: each set of keys lasts up to 2 hours instead of 1.
    long_running: bool = False
    #: A sealed grant: whether its approver's browser has handed over a live session, and until when.
    sealed_session_expires_at: dt.datetime | None = None
    approval_id: int | None = None
    #: The approval's page, where an owner approves it with a passkey.
    approval_url: str = ""
    requested_by: str = ""
    approved_by: str = ""
    approved_at: dt.datetime | None = None
    expires_at: dt.datetime | None = None
    revoked_by: str = ""
    revoked_at: dt.datetime | None = None
    created_at: dt.datetime
    #: Whose the request is: `conversation` (`session_id`, once its runner recorded one), `person` (their own token,
    #: outside any conversation), or "" for one filed before canopy recorded it, which nobody can use.
    asked_from: str = ""
    session_id: str | None = None
    session_url: str = ""
    #: What the role can never do, so what this grant will not help with (`settings.CANOPY_AWS_ROLE_NEVER`).
    role_never: list[str] = Field(default_factory=list)
    limits: list[AwsLimitOut] = Field(default_factory=list, description="The only AWS calls the keys can make; empty when "
                                                                        "the request named none: the whole role.")
    also_needs: list[str] = Field(default_factory=list, description="What the named calls usually need besides, and these "
                                                                    "keys do not allow. Advice: nothing was added.")
    #: What the keys will and will not do, and what to do about a call that is not listed, in words.
    keys_can: str = ""


def _email(user) -> str:
    return (getattr(user, "email", "") or "") if user is not None else ""


def _limits_out(row: AgentAwsRoleRequest) -> list[AwsLimitOut]:
    return [AwsLimitOut(action=each["action"], on=each["on"], resources=each["resources"], exact=each["exact"],
                        says=aws_limits.says(each)) for each in row.limits]


def _out(row: AgentAwsRoleRequest) -> AwsRoleRequestOut:
    aws_grants.settle(row)
    session = aws_askers.session_of(row)
    return AwsRoleRequestOut(
        asked_from=row.asked_from, session_id=str(session.pk) if session is not None else None,
        session_url=session_url(session),
        id=row.pk, agent=row.agent.slug, role=row.role, reason=row.reason, minutes=row.minutes, status=row.status,
        delivery=row.delivery, long_running=row.long_running,
        sealed_session_expires_at=row.sealed_session_expires_at if aws_sealed.session_ok(row) else None,
        approval_id=row.approval_id, approval_url=cards.page_url(row.approval) if row.approval_id else "",
        requested_by=_email(row.requested_by) or f"{row.agent.slug} (its own login)",
        approved_by=_email(row.approved_by), approved_at=row.approved_at, expires_at=row.expires_at,
        revoked_by=_email(row.revoked_by), revoked_at=row.revoked_at, created_at=row.created_at,
        role_never=aws_grants.never(row.role), limits=_limits_out(row),
        also_needs=aws_limits.also_needs(row.role, row.limits), keys_can=aws_limits.tell_asker(row.role, row.limits))


def _owner_or_superuser(user, agent) -> bool:
    if is_agent_login(user):
        return False
    return bool(user.is_superuser) or perms.can(user, agent.workspace_id, perms.OWN)


@router.post("/{slug}/aws-role-requests", response={201: AwsRoleRequestOut, 200: AwsRoleRequestOut,
                                                     **refusals(422)},
             summary="Ask a person to let this agent take a fenced AWS role")
# the agent's own login or turn, or a member who may work the agent; a person decides it on the approval
@gate("agent.work", "agent-login", kind="request")
def request_aws_role(request: HttpRequest, slug: str, payload: AwsRoleRequestIn):
    """File a request for a role in `settings.CANOPY_AWS_ROLE_AGENTS` (a fenced role), with the
    reason and how long it should last. It files an approval (kind `agent.aws_role`) that an owner of
    the agent's workspace or a canopy superuser approves on its page (`approval_url`) with a passkey;
    then `POST aws-credentials` vends the role to this conversation of the agent until the grant ends. 404 for a role
    canopy-web does not vend; 422 for a role vended on ask (none today: every role is fenced) or one
    this agent already gets with no approval. Name the AWS actions you will call in `actions`, each with the
    ARN it is for: the keys can then make only those calls and AWS refuses every other (`limits` and `keys_can` in the
    answer say which); another call needs a new request. With none the keys carry the whole role. 422 with
    `error: role_can_never`, before anybody is asked, for one the role can never take, naming the route to
    use instead, or `error: say_on_what` where that depends on a target you did not name; and for an ARN the
    action does not act on (`wrong_target`), a name AWS has no action for (`no_such_action`), a stack change with nothing
    to change it with (`stack_needs_more`) or limits longer than AWS takes (`limits_too_long`). The
    request and its grant belong to the conversation that asks, read from its login, or to the person whose own token
    asks; 422 for a login that proves neither. While this asker's request for the same role and the same actions is
    pending, asking again returns it (200)."""
    agent = agent_for_work(request, slug, allow_own_login=True,
                           forbidden=f"asking for an AWS role for {slug} needs the editor role or above, "
                                     "or the agent's own login")
    roles = aws_grants.roles()
    if payload.role not in roles:
        raise HttpError(404, f"canopy does not vend an AWS role named '{payload.role}'"
                             + (f" (it vends: {', '.join(sorted(roles))})" if roles else ""))
    standing = aws_grants.standing(payload.role)
    if standing is None:
        raise HttpError(422, f"{payload.role} is vended on ask and needs no approval: "
                             f"canopy aws credentials --role {payload.role}")
    if agent.slug in standing:
        raise HttpError(422, f"{agent.slug} already gets {payload.role} with no approval "
                             "(settings.CANOPY_AWS_ROLE_AGENTS)")
    if payload.delivery == AgentAwsRoleRequest.CUSTODIAL and aws_grants.sealed_only(payload.role):
        raise HttpError(422, f"{payload.role} is delivered sealed only: canopy-web cannot assume it itself. "
                             f"Ask with delivery sealed (canopy aws request --role {payload.role} --reason ...); "
                             "the approver's browser makes the keys with a passkey touch")
    if payload.long_running and payload.delivery != AgentAwsRoleRequest.SEALED:
        raise HttpError(422, "long_running needs delivery sealed: AWS ends keys canopy-web makes itself after an hour")
    if payload.delivery == AgentAwsRoleRequest.SEALED and aws_sealed.holders_key(payload.role) is None:
        raise HttpError(422, f"{payload.role} has no sealed key yet, so it can only be delivered by canopy-web "
                             "(delivery custodial); a superuser registers one on the System page")
    cannot = aws_grants.refused(payload.role, [(each.action, each.on) for each in payload.actions])
    if cannot is not None:
        action, rule = cannot
        raise ProblemError(
            422, "This AWS role can never do that",
            detail=f"nobody was asked: {payload.role} can never {rule['what']}, so AWS would refuse {action} even "
                   f"after an approval. Instead: {rule['instead']}.",
            members={"error": "role_can_never"})
    if unsaid := aws_grants.needs_a_target(payload.role, [(each.action, each.on) for each in payload.actions]):
        raise ProblemError(
            422, "Say what this is to act on",
            detail=f"nobody was asked: {payload.role} may take {unsaid} on some things and never on others, so name what "
                   f"on ({unsaid}=<name, id or ARN>).", members={"error": "say_on_what"})
    try:
        limits = aws_limits.limits_for([(each.action, each.on) for each in payload.actions],
                                       stack_has_role=payload.stack_has_role)
        if not payload.stack_has_role:
            aws_limits.check_stacks(limits)
    except aws_limits.LimitError as exc:
        raise ProblemError(422, "The keys cannot be limited to that", detail=f"nobody was asked: {exc}",
                           members={"error": exc.error}) from exc
    asker = aws_askers.of_request(request)
    mine = asker.rows()
    if mine is None:
        raise HttpError(422, aws_askers.NO_CONVERSATION)
    # Only a request for the same calls is the same request: another would get keys that refuse this work.
    pending = next((each for each in AgentAwsRoleRequest.objects.filter(
        mine, agent=agent, role=payload.role, status=AgentAwsRoleRequest.PENDING, delivery=payload.delivery,
        long_running=payload.long_running).select_related("approval", "agent") if each.limits == limits), None)
    if pending is not None and aws_grants.settle(pending).status == AgentAwsRoleRequest.PENDING:
        return Status(200, _out(pending))
    if payload.advise_first and (besides := aws_limits.also_needs(payload.role, limits)):
        raise ProblemError(
            422, "These calls usually need more", detail=f"nobody was asked: often needed too, and not listed: "
            f"{'; '.join(besides)}. Add what this work needs, or ask again as it is (canopy aws request --as-listed; over "
            "the API, without advise_first).", members={"error": "also_needs"})
    own = agent.is_own_login(request.user)
    try:
        with transaction.atomic():
            row = AgentAwsRoleRequest.objects.create(
                agent=agent, role=payload.role, reason=payload.reason.strip(), minutes=payload.minutes,
                delivery=payload.delivery, long_running=payload.long_running, limits=limits, requested_by=None if own else request.user, **asker.fields())
            approval, _ = services.create(
                kind=SLUG, params={"request": row.pk}, requested_by_agent=agent if own else None,
                requested_by_user=None if own else request.user, reason=row.reason,
                expires_in_hours=PENDING_HOURS, idempotency_key=f"{SLUG}:{row.pk}",
                session=aws_askers.session_of(row))
            row.approval = approval
            row.save(update_fields=["approval"])
    except services.ApprovalError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    return Status(201, _out(row))


@router.get("/{slug}/aws-role-requests", response=list[AwsRoleRequestOut],
            summary="This agent's AWS role requests and grants, newest first")
@gate("agent.work", "agent-login")
def list_aws_role_requests(request: HttpRequest, slug: str, role: str = "") -> list[AwsRoleRequestOut]:
    """The agent's requests for fenced AWS roles (optionally one `role`), newest first, each with its
    status as of now: `approved` is a live grant until `expires_at`."""
    agent = agent_for_work(request, slug, allow_own_login=True,
                           forbidden=f"{slug}'s AWS role requests need the editor role or above, "
                                     "or the agent's own login")
    qs = AgentAwsRoleRequest.objects.filter(agent=agent).select_related(
        "agent", "approval", "requested_by", "approved_by", "revoked_by", "session", "turn__canopy_session")
    if role:
        qs = qs.filter(role=role)
    return [_out(row) for row in qs[:LIST_MAX]]


@router.delete("/{slug}/aws-role-requests/{request_id}", response=AwsRoleRequestOut,
               summary="End a grant, or withdraw a request still waiting")
# ending a grant: whoever holds it (the conversation or person that asked), its approver, an owner of the agent's
# workspace or a superuser; withdrawing: whoever asked, an owner or a superuser. It only takes access away, so the
# holder needs nobody's approval; `revoked_by` and the settings audit say who did it.
@gate("member", setting=True, viewer_write="The route accepts any member who can see the agent, but only "
      "the conversation or person that holds the grant, its approver, an owner of the agent's workspace or "
      "a canopy superuser may end it, and only whoever asked, such an owner or a superuser may withdraw a "
      "pending request; anyone else gets 403")
def revoke_aws_role_request(request: HttpRequest, slug: str, request_id: int) -> AwsRoleRequestOut:
    """An approved grant: ended at once, so `aws-credentials` refuses the role from now (keys already
    handed out last until their own expiry, at most an hour, or two for a long-running grant). By whoever holds it (the conversation
    that asked, with the agent's login there, or the person whose own token asked), so an agent that has
    finished hands it back; by the person who approved it, an owner of the agent's workspace, or a
    canopy superuser. Another conversation of the agent gets 403. `revoked_by` says who ended it.
    A pending request: withdrawn, with its approval, by whoever asked, an owner or a superuser. 409 for
    one already closed."""
    agent = agent_for_read(request, slug)
    row = (AgentAwsRoleRequest.objects.select_related("agent", "approval", "requested_by", "approved_by")
           .filter(agent=agent, pk=request_id).first())
    if row is None:
        raise HttpError(404, f"AWS role request {request_id} not found")
    aws_grants.settle(row)
    user = request.user
    if row.status == AgentAwsRoleRequest.PENDING:
        asked = agent.is_own_login(user) if row.requested_by_id is None else row.requested_by_id == user.pk
        if not (asked or _owner_or_superuser(user, agent)):
            raise HttpError(403, "only whoever asked, an owner of the agent's workspace or a superuser can "
                                 "withdraw this request")
        with transaction.atomic():
            if row.approval_id:
                try:
                    services.supersede(row.approval_id, user, why=f"The AWS role request was withdrawn by "
                                                                 f"{_email(user) or 'its agent'}.")
                except services.ApprovalError as exc:
                    raise HttpError(exc.status, str(exc)) from exc
            row.status = AgentAwsRoleRequest.CANCELLED
            row.save(update_fields=["status"])
        return _out(row)
    if row.status != AgentAwsRoleRequest.APPROVED:
        raise HttpError(409, f"this AWS role request is already {row.status}")
    if not (row.approved_by_id == user.pk or _owner_or_superuser(user, agent)
            or aws_askers.of_request(request).holds(row)):
        raise HttpError(403, "only the conversation that asked for this grant, the person who approved it, an "
                             "owner of the agent's workspace or a superuser can end it")
    now = timezone.now()
    row.status = AgentAwsRoleRequest.REVOKED
    row.revoked_by = user
    row.revoked_at = now
    row.save(update_fields=["status", "revoked_by", "revoked_at"])
    return _out(row)


# --- sealed delivery: the approver's browser makes the session -------------------------------


class AwsSealingOut(StrictModel):
    """Everything the approver's browser needs to make a sealed grant's session: the role's key,
    sealed to them; what to ask STS; and the agent's machines to seal the session to."""

    grant: int
    role: str
    #: The role's approver key, sealed to you (open it with your vault key).
    key_value_zk: str
    key_binding: str
    key_name: str
    kv: int = 0
    #: What to ask STS (`AssumeRole`), stamped with the agent. Its `policy`, when there is one, is the session
    #: policy that holds the keys to the calls the request named: send it as `Policy`, or make no keys.
    sts: dict
    #: The only calls the keys may make, in words; empty when they carry the whole role. Not empty: `sts` has a `policy`.
    limits: list[str]
    #: The agent's machines and who vouched for each key (`ZkRecipientsOut`).
    machines: dict
    session_binding: str
    session_name: str
    #: The grant's end, once approved: a session must not outlast it.
    grant_expires_at: dt.datetime | None = None


class AwsSealedSessionIn(StrictModel):
    #: The STS session `{"AccessKeyId", "SecretAccessKey", "SessionToken", "Expiration"}` as JSON,
    #: sealed in your browser to the agent's machines (binding `aws-grant:<id>`, `AWS_SESSION`, kv 0).
    value_zk: str = Field(max_length=65536)
    expires_at: dt.datetime


def _sealed_grant(request: HttpRequest, slug: str, request_id: int) -> AgentAwsRoleRequest:
    """The sealed request, for a person in a browser. Found by slug and id alone: whoever may make
    its session holds the role's sealed key, so is a superuser (`aws_sealed.may_hold`), who need not
    be a member of the agent's workspace; `_may_seal` decides, and anyone else gets 404."""
    stepup.require_browser(request, "making a sealed AWS session")
    stepup.require_a_person(request, "making a sealed AWS session")
    row = (AgentAwsRoleRequest.objects.select_related("agent", "agent__workspace", "approval", "approved_by")
           .filter(agent__slug=slug, pk=request_id).first())
    if row is None or row.delivery != AgentAwsRoleRequest.SEALED or not aws_sealed.may_mint(request.user, row.role):
        raise HttpError(404, f"sealed AWS role request {request_id} not found")
    aws_grants.settle(row)
    return row


def _may_seal(user, row: AgentAwsRoleRequest) -> bool:
    if not aws_sealed.may_mint(user, row.role):
        return False
    if row.status == AgentAwsRoleRequest.PENDING:
        return row.approval_id is not None and services.may_approve(row.approval, user)
    return row.status == AgentAwsRoleRequest.APPROVED and row.approved_by_id == user.pk


@router.get("/{slug}/aws-role-requests/{request_id}/sealing", response=AwsSealingOut,
            summary="What your browser needs to make a sealed grant's AWS session")
# the grant's approver (or who may approve it) who holds the role's sealed key, in a browser
@gate("own", "superuser", "self")
def get_aws_sealing(request: HttpRequest, slug: str, request_id: int, sends_policy: bool = False) -> AwsSealingOut:
    """For whoever may approve this sealed request (or approved it) AND holds the role's sealed key:
    the key sealed to you, what to ask STS, and the agent's machines with who vouched for each.
    A browser only. 403 when you do not hold the role's key. `sends_policy`: say that you send `sts.policy` to AWS;
    409 `page_out_of_date` without it when the request's keys are limited to the calls it named."""
    row = _sealed_grant(request, slug, request_id)
    if not _may_seal(request.user, row):
        raise HttpError(403, "only an approver of this request who holds the role's sealed key can make its session")
    # A page opened before canopy could limit keys would drop the policy and make keys for the whole role.
    if row.limits and not sends_policy:
        raise ProblemError(409, "Reload this page", detail="this page is from before canopy could limit AWS keys to the "
                           "calls a request names; reload it, then approve", members={"error": "page_out_of_date"})
    key = aws_sealed.holders_key(row.role)
    left = (row.expires_at - timezone.now()).total_seconds() if row.expires_at else row.minutes * 60
    return AwsSealingOut(
        grant=row.pk, role=row.role, key_value_zk=key.value_zk, key_binding=aws_sealed.key_binding(row.role),
        key_name=aws_sealed.KEY_NAME,
        sts=aws_sealed.sts_request(row.agent, row.role, grant=row, caller=f"user-{request.user.pk}", seconds=int(left),
                                   at_most=row.keys_minutes * 60),
        limits=[aws_limits.says(each) for each in row.limits],
        machines=aws_sealed.agent_devices(row.agent), session_binding=aws_sealed.session_binding(row),
        session_name=aws_sealed.SESSION_NAME, grant_expires_at=row.expires_at)


@router.put("/{slug}/aws-role-requests/{request_id}/sealed-session", response=AwsRoleRequestOut,
            summary="Renew a sealed grant's AWS session, made in your browser and sealed to the agent's machines")
@gate("own", "superuser", "self", setting=True, step_up="ciphertext sealed to the agent's machines, in the "
      "approver's browser right after their per-request passkey approval; canopy-web cannot open it")
def put_aws_sealed_session(request: HttpRequest, slug: str, request_id: int, payload: AwsSealedSessionIn):
    """New keys for a live sealed grant: the person who approved it stores a session their browser
    made, sealed only to the machines that run the agent now. The first session travels with the
    approval itself (its `attachment`); this replaces it, never outlasting the grant. 409 when the
    grant is not live."""
    row = _sealed_grant(request, slug, request_id)
    if not (row.status == AgentAwsRoleRequest.APPROVED and row.approved_by_id == request.user.pk):
        raise HttpError(403, "only the person who approved this grant hands over its session")
    if not row.is_live():
        raise HttpError(409, f"this grant is {row.status}, not live")
    # Renewed before the last keys ran out, the agent never stopped: only then is there nothing to tell.
    ran_out = not aws_sealed.session_ok(row)
    try:
        aws_sealed.store_session(row, payload.value_zk, payload.expires_at)
    except aws_sealed.SealedError as exc:
        raise HttpError(422, str(exc)) from exc
    if ran_out and row.approval_id:
        transaction.on_commit(lambda: tell_new_keys_safely(row.approval_id, row.sealed_session_expires_at))
    return _out(row)
