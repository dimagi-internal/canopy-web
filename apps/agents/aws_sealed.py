"""Sealed AWS roles: the labs role keys canopy-web carries but cannot use.

The custodial path (`api_aws.py`) assumes a role with canopy-web's own task role, so whoever
runs code inside canopy-web can do the same, approval or not. Here each role has its OWN AWS
access key (an IAM user, `canopy-sealed/<role>`, that may assume only that role; connect-labs
`infra/canopy-sealed-keys.yml`), and canopy-web stores it only as a value sealed in a person's
browser (`AwsSealedKey`): `zks3`, an alg per recipient (RSA-4096 to a person or machine that has
an RSA key the browser trusts), or `zks1` while a machine's CLI cannot read zk-v3
(`frontend/src/vault/writers.ts::sealTo`). Two holders:

* **A fenced role's approvers** (`agent` null): the key is sealed to their vault keys. When one
  approves a SEALED grant (`AgentAwsRoleRequest.delivery`), ONE passkey touch on the approval's
  own challenge also opens their vault key; their browser opens the role key, asks AWS STS itself
  for a session as the agent (`sts_request`), seals it to the agent's machines (`agent_devices`)
  and sends it WITH the approval (`kinds/agent_aws_role.py::AgentAwsRole.attachment`), which stores
  it on the grant (`sealed_session`) in the same transaction: a sealed grant is never approved
  without its keys. `PUT …/sealed-session` only renews them. The approver must hold the key
  (`may_mint`), so `agent.aws_role`'s approvers for a sealed grant are its holders who may approve.
* **An agent standing for the role** (`agent` set, `settings.CANOPY_AWS_ROLE_AGENTS`): the key
  is sealed to the machines that run that agent, which open it and ask STS themselves
  (`canopy aws credentials`, the canopy CLI).

canopy-web checks each value's SHAPE and policy, that it is sealed only to who it should be
(`check_holders`, `check_devices`; a machine by its ECDH thumbprint or its RSA kid), and that
it is no downgrade (`vault_engine.refuse_downgraded_seal`); it never decrypts anything. The browser, not this list,
decides which device keys to trust: it seals only to keys endorsed by someone it trusts
(`frontend/src/vault/trust.ts::assess`), so a canopy-web that names its own key gets nothing.
"""
from __future__ import annotations

import datetime as dt
import re

from django.contrib.auth import get_user_model
from django.utils import timezone

from . import aws_grants, aws_limits
from apps.harness import device_keys
from apps.passkeys.models import UserVaultKeyset

from apps.common import crypto_policy

from .credentials import vault_engine, zk, zk_endorse
from .credentials.zk import ZkError
from .credentials.zk_seal import check_sealed_value, sealed_targets
from .models import AgentAwsRoleRequest, AwsSealedKey

#: The names the seals bind (`zk-v1` §6: binding, name, kv); kv is always 0.
KEY_NAME = "AWS_ACCESS_KEY"
SESSION_NAME = "AWS_SESSION"
KV = 0
#: How long a session lasts unless its request says otherwise: an hour, so keys taken off a runner stop working soon.
#: A longer grant gets new keys from its approver ("Make new keys"). A grant asked for as long-running gets up to two
#: (`AgentAwsRoleRequest.keys_minutes`), as far as the role's own MaxSessionDuration allows: past that AWS refuses, and
#: the approver's browser takes an hour instead (`frontend/src/aws/sts.ts`).
MAX_SESSION_SECONDS = AgentAwsRoleRequest.KEYS_MINUTES * 60
_STS_NAME = re.compile(r"[^\w+=,.@-]")


class SealedError(ValueError):
    """A sealed value canopy-web refuses to store; the message is shown as is."""


def key_binding(role: str, agent=None) -> str:
    """What a role key's seal is bound to: the approvers' copy, or one standing agent's."""
    return f"aws-role:{role}" if agent is None else f"aws-role:{role}@{agent.slug}"


def session_binding(grant: AgentAwsRoleRequest) -> str:
    return f"aws-grant:{grant.pk}"


def sts_name(text: str) -> str:
    """A value STS accepts as a session name / source identity (2-64 of [\\w+=,.@-])."""
    out = _STS_NAME.sub("-", text)[:64]
    return out if len(out) >= 2 else (out + "--")[:2]


def holders_key(role: str) -> AwsSealedKey | None:
    return AwsSealedKey.objects.filter(role=role, agent__isnull=True).first()


def standing_key(role: str, agent) -> AwsSealedKey | None:
    return AwsSealedKey.objects.filter(role=role, agent=agent).first()


def holder_ids(row: AwsSealedKey | None) -> set[int]:
    """The people a role key is sealed to."""
    if row is None:
        return set()
    return {int(t) for kind, t in sealed_targets(row.value_zk) if kind == "member" and t.isdecimal()}


def may_hold(user) -> bool:
    """Who a role's approver key may be sealed to: a canopy superuser with a vault key (the
    people who may approve every agent's AWS grant; `kinds/agent_aws_role.py`)."""
    return bool(getattr(user, "is_superuser", False) and getattr(user, "is_active", False)
                and UserVaultKeyset.objects.filter(user=user).exists())


def may_mint(user, role: str) -> bool:
    """Does `user` hold the approvers' key for `role`, so their browser can make its session?"""
    return getattr(user, "pk", None) in holder_ids(holders_key(role))


def holder_candidates() -> list[dict]:
    """Everyone a role's approver key may be sealed to, with their vault public key, and —
    as `zk_endorse.recipients` serves a person — their RSA key bound by it (`rsa_binding`)
    and the policy list (`kem_algs`) a writer picks the alg from."""
    users = get_user_model().objects.filter(is_superuser=True, is_active=True)
    keysets = {ks.user_id: ks for ks in UserVaultKeyset.objects.filter(user__in=users).select_related("user")}
    kem = crypto_policy.policy()["kem"][crypto_policy.PERSON]
    return [{"user_id": str(uid), "email": ks.user.email, "public_jwk": ks.public_jwk,
             "jkt": device_keys.thumbprint(ks.public_jwk), "kem_algs": kem,
             **({"rsa_public_jwk": ks.rsa_public_jwk, "rsa_kid": ks.rsa_kid, "rsa_binding": ks.rsa_binding}
                if ks.rsa_kid else {})}
            for uid, ks in sorted(keysets.items())]


def agent_devices(agent) -> dict:
    """The machines that run `agent`, as `ZkRecipientsOut` (devices only) with the endorsements
    of their keys, so the browser verifies each against a key it trusts before sealing. A fleet's
    machine also carries its `fleet`, so a person asked about its key is told a name they know
    (`ConfirmMachineKeysPrompt`): words for them, never a reason to trust the key."""
    fleets = {k.ecdh_jkt: f for k in zk.eligible_device_keys(agent) if (f := _fleet_words(k))}
    devices = [{**r, **({"fleet": fleets[r["target"]]} if r["target"] in fleets else {})}
               for r in zk_endorse.recipients(agent) if r["kind"] == "device"]
    tree_root, charters = fleet_charters_of(agent)
    return {"agent": agent.slug, "agent_id": str(agent.pk), "kv": agent.zk_kv, "recipients": devices,
            "endorsements": [e for e in zk_endorse.endorsements(agent) if e["kind"] == "device"],
            "declared": [], "stored": [], "tree_root": tree_root, "charters": charters}


def _fleet_words(key) -> dict | None:
    """The fleet a machine's key belongs to, and who approved its RSA key and when."""
    fleet = key.runner.fleet
    if fleet is None:
        return None
    return {"id": str(fleet.pk), "name": fleet.name, "workspace": fleet.workspace_id,
            "rsa_approved_by": getattr(key.rsa_approved_by, "email", "") or "",
            "rsa_approved_at": key.rsa_approved_at.isoformat() if key.rsa_approved_at else None}


def fleet_charters_of(agent) -> tuple[str, list[dict]]:
    """(the agent's tree root, the live fleet charters of that tree) for a browser that seals to
    its machines. A fleet machine is vouched for by its tree's charter, not one endorsement per
    machine (the box's AWS broker accepts it the same way, `runner/ec2/aws_broker.chartered`), so
    without these a sealed session skips every fleet box. Public data: the signed statement, the
    signer, and the signer's vault key when it is still the one that signed (`by_public_jwk`, else
    None). The browser verifies each signature itself and trusts only a signer it already trusts."""
    from apps.harness import fleet_charters, fleets  # noqa: PLC0415 — harness imports agents
    from apps.harness.models import FleetCharter  # noqa: PLC0415 — as above

    root = fleets.tree_root(agent.workspace_id)
    rows = list(FleetCharter.objects.filter(tree_root=root, withdrawn_at__isnull=True)
                .select_related("signer").order_by("created_at"))
    keys = dict(UserVaultKeyset.objects.filter(user_id__in={c.signer_id for c in rows})
                .values_list("user_id", "public_jwk")) if rows else {}
    out = []
    for c in rows:
        jwk = keys.get(c.signer_id)
        if jwk and device_keys.thumbprint(jwk) != c.signer_jkt:
            jwk = None  # signed with a key the signer has since replaced: nothing to verify it with
        out.append({"statement": fleet_charters.msg_of(c), "by": str(c.signer_id),
                    "by_email": getattr(c.signer, "email", "") or "", "by_jkt": c.signer_jkt,
                    "by_public_jwk": jwk or None, "sig": c.sig,
                    "rsa_kid": c.rsa_kid, "rsa_sig": c.rsa_sig})
    return root, out


def _check(value: str, what: str, devices=(), members=()) -> set[tuple[str, str]]:
    try:
        check_sealed_value(value, what)
        vault_engine.refuse_downgraded_seal(what, value, devices, members)
    except ZkError as exc:
        raise SealedError(getattr(exc, "message", None) or str(exc)) from exc
    return sealed_targets(value)


def check_holders(value: str) -> set[int]:
    """A role's approver key, sealed only to people who may hold it. Returns their ids."""
    ids = {int(t) for kind, t in sealed_targets(value) if kind == "member" and t.isdecimal()}
    targets = _check(value, KEY_NAME, members=UserVaultKeyset.objects.filter(user_id__in=ids))
    if any(kind != "member" for kind, _ in targets):
        raise SealedError("a role's approver key is sealed to people only, never to a machine")
    ids = {int(t) for _, t in targets if t.isdecimal()}
    users = {u.pk: u for u in get_user_model().objects.filter(pk__in=ids)}
    if len(ids) != len(targets) or any(not may_hold(users.get(i)) for i in ids):
        raise SealedError("a role's approver key is sealed only to canopy superusers with a vault key")
    return ids


def check_devices(value: str, agent, what: str) -> None:
    """A value for `agent`'s machines, sealed only to the device keys that run it now."""
    devices = zk.eligible_device_keys(agent)
    targets = _check(value, what, devices=devices)
    # A machine is named by its ECDH thumbprint, or its RSA kid once that key is approved.
    allowed = {t for k in devices for _, t in zk.device_targets(k)}
    if any(kind != "device" or t not in allowed for kind, t in targets):
        raise SealedError(f"{what} is sealed only to the machines that run {agent.slug} now; "
                          "read the recipients again and seal to those")


def sts_request(agent, role: str, *, grant: AgentAwsRoleRequest | None, caller: str, seconds: int, delivery: str = AgentAwsRoleRequest.SEALED,
                at_most: int = MAX_SESSION_SECONDS) -> dict:
    """The ONE stamp on an agent's AWS session, whoever asks STS (canopy-web's task role, an
    approver's browser, a standing agent's machine): the agent as sticky SourceIdentity, and tags
    naming the agent, the caller and how the keys were delivered, so CloudTrail reads alike. `grant`: the
    approved request the keys are made under, None for a role the agent stands for; when it names its AWS
    actions the stamp carries `policy`, the session policy that refuses every other call (`aws_limits`), and
    a signer sends it or makes no keys."""
    policy = aws_limits.session_policy(grant.limits) if grant is not None else ""
    return {**({"policy": policy} if policy else {}),
            "role_arn": aws_grants.roles().get(role, ""), "role_session_name": sts_name(f"canopy-{agent.slug}"),
            "source_identity": sts_name(f"canopy-agent-{agent.slug}"),
            "tags": [{"Key": "agent", "Value": agent.slug}, {"Key": "caller", "Value": sts_name(caller)},
                     {"Key": "delivery", "Value": delivery}],
            "duration_seconds": max(900, min(int(seconds), at_most)), "region": "us-east-1"}


def session_ok(grant: AgentAwsRoleRequest, now=None) -> bool:
    now = now or timezone.now()
    return bool(grant.sealed_session and grant.sealed_session_expires_at and grant.sealed_session_expires_at > now)


def no_keys_yet(grant: AgentAwsRoleRequest) -> str:
    """Why a live sealed grant has no working keys, and what to do."""
    again = "ask its approver to open the request's page and press 'Make new keys'"
    if grant.sealed_session and grant.sealed_session_expires_at:
        long = "" if grant.long_running else (". If one step of the work runs longer than an hour, say so when you next "
                                              "ask (long_running): keys then last up to 2 hours")
        return (f"grant {grant.pk}'s keys ran out at {grant.sealed_session_expires_at:%H:%M} UTC; the grant itself lasts "
                f"until {grant.expires_at:%H:%M} UTC, so {again}{long}")
    return f"grant {grant.pk} is approved, but its approver's browser has not handed over its keys; {again}"


def store_session(grant: AgentAwsRoleRequest, value: str, expires_at: dt.datetime) -> AgentAwsRoleRequest:
    """A session the approver's browser made, sealed to the agent's machines: with the approval
    (`AgentAwsRole.execute`), or renewing it (`PUT …/sealed-session`).
    The session cannot outlast the grant; a later one replaces it."""
    check_devices(value, grant.agent, SESSION_NAME)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=dt.timezone.utc)
    if grant.expires_at is not None and expires_at > grant.expires_at + dt.timedelta(minutes=5):
        raise SealedError("the session ends after the grant does; ask STS for no longer than the grant's time left")
    if expires_at > timezone.now() + dt.timedelta(minutes=grant.keys_minutes + 5):
        raise SealedError(f"this grant's keys last at most {grant.keys_minutes} minutes at a time; ask STS for no longer")
    grant.sealed_session, grant.sealed_session_expires_at = value, expires_at
    grant.save(update_fields=["sealed_session", "sealed_session_expires_at"])
    return grant


def live_sealed_grant(agent, role: str, asker, now=None, only: int | None = None) -> AgentAwsRoleRequest | None:
    """`asker`'s live sealed grant (`aws_grants.live_grant`)."""
    return aws_grants.live_grant(agent, role, asker, delivery=AgentAwsRoleRequest.SEALED, now=now, only=only)
