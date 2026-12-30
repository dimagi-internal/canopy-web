"""Sealed AWS roles over REST: the role keys canopy-web carries as ciphertext, and an agent's
sealed credentials. The rules are `apps/agents/aws_sealed.py`'s module docstring.

* `/api/aws/sealed-keys…` — a canopy superuser registers a role's own AWS key from their
  browser, sealed there: to the approvers (people) or to one standing agent's machines.
  canopy-web keeps only ciphertext and the key's (public) id.
* `POST /api/agents/{slug}/aws-credentials/sealed` — the agent's machine asks for what it can
  open: its standing key for the role, or the session an approver's browser sealed to it for a
  live grant. `canopy aws credentials` opens it with the machine's key and, for a standing key,
  asks STS itself. 404 `no_sealed_source` sends it to the custodial `aws-credentials`.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from django.contrib.auth import get_user_model
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError
from pydantic import Field

from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.errors import ProblemError
from apps.api.route_gates import gate
from apps.passkeys import stepup
from apps.tokens import kinds as token_kinds

from . import aws_askers, aws_grants, aws_limits, aws_sealed
from .gates import agent_for_work
from .models import AwsSealedKey

router = Router(auth=session_auth, tags=["agents"])
keys_router = Router(auth=session_auth, tags=["aws"])


# --- the role keys (a superuser's browser) -----------------------------------------------------


class AwsSealedKeyOut(Schema):
    role: str
    #: The standing agent the key is sealed to the machines of; "" for the approvers' copy.
    agent: str = ""
    access_key_id: str
    #: Approvers' copy: who holds it (their emails). Standing: how many machines it is sealed to.
    holders: list[str] = []
    machines: int = 0
    created_by: str = ""
    updated_at: dt.datetime


class AwsSealedRoleOut(Schema):
    role: str
    role_arn: str
    summary: str = ""
    #: The agents standing for the role, each of which may have its own sealed key.
    standing: list[str] = []
    keys: list[AwsSealedKeyOut] = []
    #: What a key for this role is sealed under (`zk-v1` binding and name, kv 0): the approvers' copy,
    #: and each standing agent's (`agent` -> binding). Seal with exactly these.
    key_name: str = aws_sealed.KEY_NAME
    approvers_binding: str = ""
    standing_bindings: dict[str, str] = {}


class AwsSealedHolderOut(Schema):
    user_id: str
    email: str
    public_jwk: dict
    jkt: str
    #: Their RSA-4096 key, its kid and their P-256 key's signature over it (`rsa_binding`),
    #: when they have one: a writer verifies the binding, then seals RSA to it.
    rsa_public_jwk: dict | None = None
    rsa_kid: str = ""
    rsa_binding: dict | None = None
    #: The policy's algs for a person, preferred first (`crypto_policy`).
    kem_algs: list[str] | None = None


class AwsSealedKeyIn(Schema):
    access_key_id: str = Field(pattern=r"^(AKIA|ASIA)[A-Z0-9]{12,28}$",
                               description="The key's id (not secret), so people can match it to its IAM user.")
    #: The key, `{"AccessKeyId", "SecretAccessKey"}` as JSON, sealed in your browser (`zks1` or `zks3`,
    #: binding `aws-role:<role>` or `aws-role:<role>@<agent>`, name `AWS_ACCESS_KEY`, kv 0).
    value_zk: str = Field(max_length=65536)
    #: A standing agent's machines; "" for the approvers.
    agent: str = ""


def _superuser(request: HttpRequest, what: str) -> None:
    user = request.user
    if not (getattr(user, "is_superuser", False) and user.is_active):
        raise HttpError(403, f"{what} is for a canopy superuser")


def _key_out(row: AwsSealedKey) -> AwsSealedKeyOut:
    users = get_user_model().objects.filter(pk__in=aws_sealed.holder_ids(row)) if row.agent_id is None else []
    machines = 0 if row.agent_id is None else len(aws_sealed.sealed_targets(row.value_zk))
    return AwsSealedKeyOut(role=row.role, agent=row.agent.slug if row.agent_id else "",
                           access_key_id=row.access_key_id, holders=sorted(u.email for u in users),
                           machines=machines, created_by=getattr(row.created_by, "email", "") or "",
                           updated_at=row.updated_at)


def _act_as_write(request: HttpRequest) -> bool:
    """An act-as-you WRITE permission (`harness.act_as`): the person approved it with a passkey touch
    made for that one request, at most 30 minutes ago and only while its turn runs. It stands in for
    their browser's step-up; a read permission, a PAT, a caller or agent token never does."""
    grant = getattr(request, "act_as_grant", None)
    return bool(grant is not None and getattr(request, "auth_method", "") == token_kinds.ACT_AS
                and grant.scope == "write")


def _role(role: str) -> str:
    if role not in aws_grants.roles():
        raise HttpError(404, f"canopy does not vend an AWS role named '{role}'")
    return role


@keys_router.get("/sealed-keys", response=list[AwsSealedRoleOut], summary="Each AWS role and its sealed keys")
@gate("superuser")
def list_aws_sealed_keys(request: HttpRequest) -> list[AwsSealedRoleOut]:
    """Every role canopy vends, the agents standing for it, and the sealed keys registered for it
    (ids and who holds them; never a value canopy-web could use)."""
    _superuser(request, "Sealed AWS keys")
    rows = list(AwsSealedKey.objects.select_related("agent", "created_by"))
    standing_agents = {a.slug: a for a in Agent.objects.filter(
        slug__in={s for role in aws_grants.roles() for s in (aws_grants.standing(role) or [])})}
    out = []
    for role, arn in sorted(aws_grants.roles().items()):
        standing = aws_grants.standing(role) or []
        out.append(AwsSealedRoleOut(
            role=role, role_arn=arn, summary=aws_grants.summary(role), standing=standing,
            keys=[_key_out(r) for r in rows if r.role == role], approvers_binding=aws_sealed.key_binding(role),
            standing_bindings={s: aws_sealed.key_binding(role, standing_agents[s])
                               for s in standing if s in standing_agents}))
    return out


@keys_router.get("/sealed-keys/holders", response=list[AwsSealedHolderOut],
                 summary="Who a role's approver key may be sealed to (public keys)")
@gate("superuser")
def list_aws_sealed_key_holders(request: HttpRequest) -> list[AwsSealedHolderOut]:
    """canopy superusers with a vault key, each with its public key. This list is canopy-web's
    claim: check each key against one you trust before sealing to it."""
    _superuser(request, "Sealed AWS keys")
    return [AwsSealedHolderOut(**h) for h in aws_sealed.holder_candidates()]


@keys_router.get("/sealed-keys/machines/{slug}", response=dict,
                 summary="The machines that run a standing agent, with who vouched for each key")
@gate("superuser")
def list_aws_sealed_key_machines(request: HttpRequest, slug: str) -> dict:
    """The agent's device keys and their endorsements (`ZkRecipientsOut`): seal only to keys
    endorsed by someone you trust."""
    _superuser(request, "Sealed AWS keys")
    agent = Agent.objects.filter(slug=slug).first()
    if agent is None:
        raise HttpError(404, f"no agent {slug}")
    return aws_sealed.agent_devices(agent)


@keys_router.put("/sealed-keys/{role}", response=AwsSealedKeyOut,
                 summary="Register a role's own AWS key, sealed in your browser")
@gate("superuser", setting=True, step_up=True)
def put_aws_sealed_key(request: HttpRequest, role: str, payload: AwsSealedKeyIn) -> AwsSealedKeyOut:
    """Store the role's key as ciphertext: sealed to the approvers (superusers with a vault key),
    or to the machines that run an agent standing for the role. A superuser in their browser after a
    passkey step-up, or an agent under their act-as-you write permission (approved with a passkey
    touch made for that request); canopy-web checks who it is sealed to and never opens it. Replaces
    the one before."""
    _superuser(request, "Registering a sealed AWS key")
    if not _act_as_write(request):
        stepup.require_browser(request, "registering a sealed AWS key")
        stepup.require_recent_step_up(request)
    _role(role)
    agent = None
    if payload.agent:
        agent = Agent.objects.filter(slug=payload.agent).first()
        if agent is None:
            raise HttpError(404, f"no agent {payload.agent}")
        if agent.slug not in (aws_grants.standing(role) or []):
            raise HttpError(422, f"{agent.slug} does not stand for {role} (settings.CANOPY_AWS_ROLE_AGENTS): "
                                 "its access comes from a grant a person approves, not a key of its own")
    try:
        if agent is None:
            aws_sealed.check_holders(payload.value_zk)
        else:
            aws_sealed.check_devices(payload.value_zk, agent, aws_sealed.KEY_NAME)
    except aws_sealed.SealedError as exc:
        raise HttpError(422, str(exc)) from exc
    row, _ = AwsSealedKey.objects.update_or_create(
        role=role, agent=agent,
        defaults={"access_key_id": payload.access_key_id, "value_zk": payload.value_zk, "created_by": request.user})
    return _key_out(row)


@keys_router.delete("/sealed-keys/{role}", response=dict, summary="Forget a role's sealed key")
@gate("superuser", setting=True)
def delete_aws_sealed_key(request: HttpRequest, role: str, agent: str = "") -> dict:
    """Delete the approvers' copy (or `agent`'s). Deactivate the key in IAM as well: its holders
    could have kept a copy."""
    _superuser(request, "Deleting a sealed AWS key")
    n, _ = AwsSealedKey.objects.filter(role=_role(role), **({"agent__slug": agent} if agent else
                                                            {"agent__isnull": True})).delete()
    return {"deleted": n}


# --- the agent's machine ------------------------------------------------------------------------


class AwsSealedCredentialsIn(Schema):
    role: str
    grant: int | None = Field(default=None, description="Only this grant's keys (a request's id), when you hold several "
                                                        "for the role. A role you stand for needs no grant and ignores it.")


class AwsSealedCredentialsOut(Schema):
    #: `key`: the agent's standing key for the role; open it and call STS with `sts`.
    #: `session`: a session an approver's browser made and sealed to this machine.
    kind: Literal["key", "session"]
    value_zk: str
    binding: str
    name: str
    kv: int = 0
    #: For `key`: what to ask STS (`AssumeRole`), stamped with the agent.
    sts: dict | None = None
    #: For `session`: when its keys end.
    expires_at: dt.datetime | None = None
    grant: int | None = None
    #: The only calls these keys can make, in words; empty when they carry the whole role.
    limits: list[str] = []


@router.post("/{slug}/aws-credentials/sealed", response=AwsSealedCredentialsOut,
             summary="This agent's sealed AWS credentials for a role, for its machine to open")
# the agent's own login, or agent.work — with a token; ciphertext only this agent's machines open
@gate("agent.work", "agent-login", kind="ephemeral-credential",
      step_up="ciphertext sealed to the agent's machines: nothing a browser could use")
def agent_aws_sealed_credentials(request: HttpRequest, slug: str, payload: AwsSealedCredentialsIn):
    """What this agent's machine can open for `role`: its standing key (`kind: key`, with what to
    ask STS), or the session an approver sealed to it for its live sealed grant (`kind: session`).
    A grant answers only the conversation that asked for it. With neither: 403 `approval_required` for a role
    delivered sealed only, else 404 `no_sealed_source` (use `POST aws-credentials`); 409 `session_pending`
    while a sealed grant waits for its approver's browser to hand the session over."""
    agent = agent_for_work(request, slug, allow_own_login=True,
                           forbidden=f"AWS credentials for {slug} need the editor role or above, "
                                     "or the agent's own login")
    if stepup.is_browser(request):
        raise ProblemError(403, "A token is required", detail="sealed AWS credentials go to the agent's machine")
    role = _role(payload.role)
    standing = aws_sealed.standing_key(role, agent)
    if standing is not None and agent.slug in (aws_grants.standing(role) or []):
        caller = "agent-login" if agent.is_own_login(request.user) else f"user-{request.user.pk}"
        return AwsSealedCredentialsOut(
            kind="key", value_zk=standing.value_zk, binding=aws_sealed.key_binding(role, agent),
            name=aws_sealed.KEY_NAME, sts=aws_sealed.sts_request(agent, role, grant=None, caller=caller, seconds=3600))
    grant = aws_sealed.live_sealed_grant(agent, role, aws_askers.of_request(request), only=payload.grant)
    if grant is not None:
        if not aws_sealed.session_ok(grant):
            raise ProblemError(409, "Waiting for the approver's browser",
                               detail=aws_sealed.no_keys_yet(grant),
                               members={"error": "session_pending", "grant": grant.pk})
        return AwsSealedCredentialsOut(kind="session", value_zk=grant.sealed_session,
                                       binding=aws_sealed.session_binding(grant), name=aws_sealed.SESSION_NAME,
                                       expires_at=grant.sealed_session_expires_at, grant=grant.pk,
                                       limits=[aws_limits.says(each) for each in grant.limits])
    if aws_grants.sealed_only(role) and agent.slug not in (aws_grants.standing(role) or []):
        raise aws_grants.needs_approval(agent, role, only=payload.grant)
    raise ProblemError(404, "No sealed source", detail=f"{agent.slug} has no sealed key or sealed grant for {role}",
                       members={"error": "no_sealed_source"})


class AwsVouchOut(Schema):
    #: The vouched machine's ECDH key thumbprint (`target` and `key_jkt` are the same for a device).
    key_jkt: str
    #: The voucher's vault key thumbprint, and their zk-v1 §7 signature (b64u P1363) over
    #: `canopy-vault/v1/endorse|<agent_id>|device|<key_jkt>|<key_jkt>`.
    by_jkt: str
    sig: str
    by_email: str = ""


class AwsCharterOut(Schema):
    #: The signed fleet charter statement (`apps/harness/fleet_charters.msg`): its tree, fleet,
    #: the fleet's ECDH key thumbprint, AWS account, role, owner and when.
    statement: str
    #: The signer's vault key thumbprint and their zk-v1 §7 signature over `statement`.
    by_jkt: str
    sig: str
    by_email: str = ""


class AwsVouchesOut(Schema):
    agent: str
    agent_id: str
    vouches: list[AwsVouchOut] = []
    #: The live fleet charters of the agent's organisation: a person's approval of a fleet's
    #: key for every agent of the tree, which a fleet machine's broker also accepts.
    charters: list[AwsCharterOut] = []


@router.get("/{slug}/aws-credentials/vouches", response=AwsVouchesOut,
            summary="Who vouched for the machines that run this agent, for its machine's AWS broker")
# public signatures over public keys; the box's broker verifies them against keys it pins
@gate("agent.work", "agent-login")
def agent_aws_vouches(request: HttpRequest, slug: str):
    """The people's signed vouches that each machine running this agent may read it (its device
    endorsements), and the live fleet charters of its organisation.
    `canopy aws credentials` hands them to the machine's AWS broker, which gives
    read-only keys only to a runner whose own key a person it trusts vouched for."""
    agent = agent_for_work(request, slug, allow_own_login=True,
                           forbidden=f"{slug}'s vouches need the editor role or above, or the agent's own login")
    from apps.harness import fleet_charters, fleets  # noqa: PLC0415 — harness imports agents
    from apps.harness.models import FleetCharter  # noqa: PLC0415 — as above

    charters = (FleetCharter.objects.filter(tree_root=fleets.tree_root(agent.workspace_id), withdrawn_at__isnull=True)
                .select_related("signer").order_by("created_at"))
    return AwsVouchesOut(agent=agent.slug, agent_id=str(agent.pk), vouches=[
        AwsVouchOut(key_jkt=e["key_jkt"], by_jkt=e["by_jkt"], sig=e["sig"], by_email=e["by_email"])
        for e in aws_sealed.agent_devices(agent)["endorsements"] if e["target"] == e["key_jkt"]],
        charters=[AwsCharterOut(statement=fleet_charters.msg_of(c), by_jkt=c.signer_jkt, sig=c.sig,
                                by_email=getattr(c.signer, "email", "") or "") for c in charters])
