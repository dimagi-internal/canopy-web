"""What canopy-web makes for an agent at the agent's own request, and how the agent stores it.

canopy-web never holds an agent's vault key, so a value it makes (a test person's token, the
agent's own login rotated after a leak) cannot be written under it here. Instead:

1. The request comes from a machine that runs the agent and proves it with its device key (the
   `DPoP` or `X-Canopy-Aws-Proof` proof `/credentials/resolve` takes:
   `credential_resolve.device_key_from_proof`), from a box that works for a member of the vault
   and holds a copy of the vault key at the current kv. Without that proof the request is refused
   (409 `cli_required`) and nothing is made: the MCP tools land here and say which `canopy`
   command to run instead.
2. canopy-web makes the value and locks it ONLY to that device key (`zk_seal.seal_for_readers`
   with that one machine), in an `AgentVaultMint` that lives `TTL`. It answers with that sealed
   value and the device's own copy of the vault key (the one resolve would hand it).
3. The machine opens the value, encrypts it `zk1` under the vault key and writes it to
   `PUT /api/agents/{slug}/vault/mints/{id}` (`store`): once, from the same login and the same
   device, at the current kv, add-only unless the record replaces (the agent's own login).
4. A record not stored by `expires_at` (`sweep_expired`), or abandoned (`abandon`), undoes what
   it made: its token is revoked, a test person made for it removed, a rotation recorded failed.

So every value of this kind enters the vault as `zk1` the moment it is made, written by a
holder of the vault key, and there is nothing to settle later (docs/architecture/vault.md
§ How a value enters a vault).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging

from django.db import transaction
from django.utils import timezone

from apps.events import audit
from apps.tokens.models import PersonalToken

from ..models import Agent, AgentCredential, AgentPatRotation, AgentVaultMint, AgentVaultWrap
from . import credential_resolve, pat_rotation, vault_members, zk, zk_seal
from .zk import ZkError

logger = logging.getLogger(__name__)

#: How long a machine has to store what it asked for.
TTL = dt.timedelta(minutes=15)

CLI_REQUIRED = "cli_required"


class MintRefused(Exception):
    """Nothing was made (or stored); the message says why and what to do."""

    def __init__(self, message: str, status: int = 409, code: str = ""):
        super().__init__(message)
        self.status = status
        self.code = code


def cli_hint(command: str) -> str:
    return (f"canopy-web locks what it makes for an agent to the one machine that asked, which then "
            f"stores it under the agent's vault key; that takes the `canopy` CLI on a machine that runs "
            f"the agent: run `{command}` there")


def proving_device(request, agent: Agent, *, command: str):
    """`(device key, its copy of the vault key)` of the machine this request comes from, or
    MintRefused saying why not. The machine must prove itself as `/credentials/resolve` asks
    (an approved key on a box that runs `agent`), work for a member of the vault, and hold a
    copy of the vault key at the current kv: everything it needs to store the value, checked
    before anything is made."""
    if not getattr(request, "auth_method", None):
        # A browser session never receives a value, sealed or not.
        raise MintRefused(cli_hint(command), 409, CLI_REQUIRED)
    device_key, refused, _unrouted = credential_resolve.device_key_from_proof(request, agent)
    rtok = getattr(request, "runner_token", None)
    if device_key is not None and rtok is not None and device_key.runner_id != rtok.runner_id:
        device_key = None
        refused = "the device proof is another box's than this runner token's"
    if device_key is None:
        why = f" ({refused})" if refused and refused != "no device proof" else ""
        raise MintRefused(cli_hint(command) + why, 409, CLI_REQUIRED)
    if not vault_members.device_works_for_a_member(agent, device_key):
        raise MintRefused(f"{device_key.runner.name} works for someone who is not a member of {agent.slug}'s "
                          "vault, so it could not store the value", 403, "not_a_vault_member")
    if not agent.zk_kv:
        raise MintRefused(f"{agent.slug} has no vault key yet, so nothing can be stored under it", 409,
                          "zk_no_vault_key")
    wrap = (AgentVaultWrap.objects.filter(agent=agent, kv=agent.zk_kv, kind="device", device_key=device_key).first()
            or zk.fleet_copy(agent, device_key))
    if wrap is None:
        raise MintRefused(f"{device_key.runner.name} holds no copy of {agent.slug}'s vault key at kv "
                          f"{agent.zk_kv}, so it could not store the value; it gets one once it is granted",
                          409, "zk_wrap_missing")
    return device_key, wrap.wrap


def mint(agent: Agent, *, name: str, raw: str, device_key, requested_by, purpose: str, token=None,
         test_person=None, old_token=None, replaces: bool = False, reason: str = "") -> AgentVaultMint:
    """Lock `raw` to `device_key` alone and keep the record. The caller forgets `raw`."""
    sealed = zk_seal.seal_for_readers(raw, agent_id=str(agent.pk), name=name, kv=agent.zk_kv,
                                      devices=[device_key], keysets=[])
    return AgentVaultMint.objects.create(
        agent=agent, name=name, purpose=purpose, value_sealed=sealed, device_key=device_key,
        requested_by=requested_by, token=token, old_token=old_token, test_person=test_person,
        replaces=replaces, reason=reason[:400], expires_at=timezone.now() + TTL)


def mint_own_login(agent: Agent, *, actor, presented_token_id, device_key, reason: str) -> AgentVaultMint:
    """A new token for the agent's own login, locked to `device_key`, replacing its stored
    `CANOPY_WEB_PAT` once stored. Nothing about the current token changes until then; the one it
    will retire is named now (`pat_rotation`'s choice: the token the last rotation minted, else
    the one the agent called with — the one it leaked)."""
    from .. import services  # noqa: PLC0415 — services imports the credentials package

    with transaction.atomic():
        agent = Agent.objects.select_for_update(of=("self",)).select_related("user").get(pk=agent.pk)
        old = pat_rotation._current_token(agent)
        if old is None and presented_token_id is not None:
            old = PersonalToken.objects.filter(pk=presented_token_id, user_id=agent.user_id,
                                               revoked_at__isnull=True).first()
        now = timezone.now()
        raw, new = PersonalToken.create_for_user(
            user=agent.user, label=f"{agent.slug} agent (rotated {now:%Y-%m-%d})"[:100],
            ttl_days=services.agent_token_ttl_days())
        try:
            return mint(agent, name=pat_rotation.CANOPY_PAT_REF, raw=raw, device_key=device_key,
                        requested_by=actor, purpose=AgentVaultMint.OWN_LOGIN, token=new, old_token=old,
                        replaces=True, reason=reason)
        finally:
            del raw


def out(m: AgentVaultMint, wrap: dict) -> dict:
    """What the machine needs to store it: the sealed value, its own copy of the vault key, the
    kv and the agent id both are bound to. Never a plaintext."""
    return {"id": m.id, "agent": m.agent.slug, "agent_id": str(m.agent_id), "name": m.name,
            "kv": m.agent.zk_kv, "value_sealed": m.value_sealed, "wrap": wrap,
            "replaces": m.replaces, "expires_at": m.expires_at}


def _sha(value: str) -> str:
    return hashlib.sha256((value or "").encode()).hexdigest()


def _record(agent: Agent, mint_id, request) -> AgentVaultMint:
    """The open record, for the login that asked, proved by the device it was locked to."""
    m = (AgentVaultMint.objects.select_for_update(of=("self",)).select_related("device_key__runner", "test_person")
         .filter(pk=mint_id, agent=agent).first())
    if m is None or m.requested_by_id != request.user.pk:
        raise MintRefused("no such value waiting for you", 404, "not_found")
    if not m.open:
        raise MintRefused("this value was already stored, or its time ran out and it was undone", 409, "mint_closed")
    if m.expires_at <= timezone.now():
        raise MintRefused("its time ran out; it is being undone — ask for a new one", 409, "mint_expired")
    device_key, _refused, _unrouted = credential_resolve.device_key_from_proof(request, agent)
    if device_key is None or device_key.pk != m.device_key_id:
        raise MintRefused(f"only the machine it was locked to ({m.device_key.runner.name}) stores it, "
                          "with its device proof", 403, "foreign_device")
    return m


def store(agent: Agent, mint_id, *, request, kv: int, value_zk: str) -> tuple[AgentVaultMint, str]:
    """Write the agent's `zk1` value for an open record: once, at the current kv, add-only unless
    the record replaces. Finishes what the record is for (a test person's vault entry, the
    rotation's overlap). Returns the record and what storing it did beyond the vault. Raises
    MintRefused or ZkError; nothing is written then."""
    detail = ""
    with transaction.atomic():
        agent = zk._locked(agent)
        m = _record(agent, mint_id, request)
        if kv != agent.zk_kv:
            raise ZkError(409, "zk_kv_mismatch",
                          f"{agent.slug}'s vault key is at kv {agent.zk_kv}, not {kv}: ask for a new value")
        value_zk = zk.check_value_zk(value_zk, m.name)
        existing = AgentCredential.objects.filter(agent=agent, name=m.name).first()
        if existing is not None and not m.replaces:
            raise MintRefused(f"{agent.slug}'s vault already holds {m.name}; this value only adds", 409,
                              "already_set")
        AgentCredential.objects.update_or_create(
            agent=agent, name=m.name,
            defaults={"value_zk": value_zk, "kv": agent.zk_kv, "updated_by": request.user})
        now = timezone.now()
        m.stored_at, m.value_sealed = now, ""
        m.save(update_fields=["stored_at", "value_sealed"])
        if m.purpose == AgentVaultMint.TEST_PERSON and m.test_person_id:
            tp = m.test_person
            tp.vault_value_sha = _sha(value_zk)
            tp.save(update_fields=["vault_value_sha"])
        elif m.purpose == AgentVaultMint.OWN_LOGIN:
            detail = _finish_rotation(agent, m, now)
    audit.note_change(scope=f"agent:{agent.slug}/vault/{m.name}", before="", after=f"stored ({m.purpose})")
    return m, detail


def _finish_rotation(agent: Agent, m: AgentVaultMint, now) -> str:
    """The new login is in the vault: the old token keeps working for the overlap and is then
    revoked, as every rotation does (`pat_rotation`); every other long-lived token of the login
    ends with the overlap too."""
    old = PersonalToken.objects.filter(pk=m.old_token_id, revoked_at__isnull=True).first() if m.old_token_id else None
    revoke_after = None
    if old is not None:
        revoke_after = now + pat_rotation.OVERLAP
        if old.expires_at is None or old.expires_at > revoke_after:
            PersonalToken.objects.filter(pk=old.pk).update(expires_at=revoke_after)
    strays = pat_rotation._expire_strays(agent, keep=m.token, now=now) if m.token_id else 0
    detail = ("old token stays valid for 24 h, then is revoked" if old is not None else
              "the stored value was not a live token of this agent's login; nothing revoked")
    if strays:
        detail += f"; {strays} other long-lived token(s) of its login expire in 24 h"
    if m.reason:
        detail += f". Self-requested: {m.reason}"
    row = AgentPatRotation.objects.create(
        agent=agent, status=AgentPatRotation.ROTATED, trigger="self", detail=detail[:500], old_token=old,
        new_token=m.token, revoke_after=revoke_after, actor=m.requested_by)
    Agent.objects.filter(pk=agent.pk).update(pat_rotated_at=now)
    transaction.on_commit(lambda: pat_rotation._event(agent, row))
    if revoke_after is not None:
        return f"rotated: the old token stops working at {revoke_after.isoformat()}"
    return ("rotated, but the stored value was not a live token canopy-web knows of this login, so nothing "
            "was revoked: find the leaked token in GET /api/tokens/ and revoke it")


def abandon(agent: Agent, mint_id, *, request) -> None:
    """The machine could not store it: undo what the record made, now."""
    with transaction.atomic():
        agent = zk._locked(agent)
        m = (AgentVaultMint.objects.select_for_update(of=("self",)).select_related("test_person")
             .filter(pk=mint_id, agent=agent).first())
        if m is None or m.requested_by_id != request.user.pk:
            raise MintRefused("no such value waiting for you", 404, "not_found")
        if not m.open:
            return
        _undo(m, why="the machine that asked could not store it")


def _undo(m: AgentVaultMint, *, why: str) -> None:
    """Revoke what `m` made and close it. Inside a transaction."""
    from .. import testpeople  # noqa: PLC0415 — testpeople imports this module

    now = timezone.now()
    if m.token_id:
        PersonalToken.objects.filter(pk=m.token_id, revoked_at__isnull=True).update(revoked_at=now)
    tp = m.test_person
    if (m.purpose == AgentVaultMint.TEST_PERSON and tp is not None and not tp.adopted
            and not tp.vault_value_sha and tp.user.is_active):
        # Made for this value and never given it: it goes, as a deleted test person does.
        testpeople.remove(tp)
    if m.purpose == AgentVaultMint.OWN_LOGIN:
        row = AgentPatRotation.objects.create(
            agent=m.agent, status=AgentPatRotation.FAILED, trigger="self",
            detail=f"the new token was never stored ({why}); it is revoked and the current one stays"[:500],
            actor=m.requested_by)
        transaction.on_commit(lambda: pat_rotation._event(m.agent, row))
    m.closed_at, m.value_sealed = now, ""
    m.save(update_fields=["closed_at", "value_sealed"])


def close_for(test_person) -> None:
    """A test person removed or released: its open records close (its tokens are revoked by
    whoever removes it)."""
    AgentVaultMint.objects.filter(test_person=test_person, stored_at__isnull=True, closed_at__isnull=True) \
        .update(closed_at=timezone.now(), value_sealed="")


def sweep_expired(now=None) -> int:
    """The tick: every record whose time ran out unstored is undone. Returns how many."""
    now = now or timezone.now()
    n = 0
    for pk in AgentVaultMint.objects.filter(stored_at__isnull=True, closed_at__isnull=True,
                                            expires_at__lte=now).values_list("pk", flat=True):
        try:
            with transaction.atomic():
                m = (AgentVaultMint.objects.select_for_update(of=("self",)).select_related("agent", "test_person__user")
                     .filter(pk=pk, stored_at__isnull=True, closed_at__isnull=True).first())
                if m is not None:
                    _undo(m, why=f"not stored within {int(TTL.total_seconds() // 60)} minutes")
                    n += 1
        except Exception:  # noqa: BLE001 — one bad record must not stop the rest
            logger.exception("vault mint sweep failed for %s", pk)
    return n
