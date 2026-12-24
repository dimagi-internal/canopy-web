"""The one set of zero-knowledge vault rules, for an agent's vault and a workspace vault.

Both kinds of vault speak the same formats (`docs/vault/zk-v1/`) and obey the same
rules: who may be handed a copy of the key (a wrap), what a write that makes or
replaces the key must carry (a way back, a copy the writer can open, every value
re-encrypted), the key-version checks, and the read a member's client grants and
rotates from. They differ only in where their rows live — an agent's on the agent
(`AgentVaultWrap`, `AgentCredential`, `Agent.zk_kv`), a workspace vault's on the
vault (`VaultKeyWrap`, `VaultSecret`, `Vault.kv`) — and in who is eligible, which
each kind's module decides. A `Store` names those differences; everything else is
written here once, so a rule added to one kind of vault reaches the other.

`zk.py` (an agent's vault) and `workspace_vaults.py` keep their public functions and
build their store; the shared leaf helpers (`value_digest`) are also read by `accounts` and
`capabilities.slot_data`, which is why this module imports no vault of its own.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.utils import timezone

from apps.common import crypto_policy, crypto_registry, ecdh_es

from . import rotation_campaigns

# A module reference, not names: `zk` imports this module while it is still loading.
from . import zk as _zk

logger = logging.getLogger(__name__)


@dataclass
class Store:
    """Where one vault's rows live, and who may hold its key."""

    #: How the vault is named in a message ("echo", "Acme shared").
    label: str
    #: Its current key version (0: no key yet).
    kv: int
    #: The wrap model, and the keyword it takes the vault by (`agent=` or `vault=`).
    wrap_model: Any
    secret_model: Any
    owner_kw: dict
    eligible_devices: Callable[[], list]
    eligible_members: Callable[[], list]
    #: Re-read the vault's row under a lock and return its store.
    lock: Callable[[], "Store"]
    #: Record the new key version.
    save_kv: Callable[[int], None]
    #: A value sealed to its readers (`zks1`/`zks3`) is accepted: before the vault has a key
    #: (kv 0, where it is the only way in), and once it has one only from a caller that says so
    #: (`set_values(take_sealed=True)`: a secret request answered by someone holding no copy).
    accepts_sealed: bool = False
    #: Message tails.
    device_scope: str = ""
    member_scope: str = ""
    #: A person's role in the vault (`owner`, `admin`, `member`), so the browser can record
    #: it in the vault's signed record when it grants them.
    role_of: Callable[[int], str] | None = None
    #: The vault's `Vault` row, read when a rule needs it: its floor (`Vault.kem_floor`) and
    #: whether a rotation campaign is due on it (`rotation_campaigns`).
    vault_row: Callable[[], Any] | None = None

    def wraps(self):
        return self.wrap_model.objects.filter(**self.owner_kw)

    def secrets(self):
        return self.secret_model.objects.filter(**self.owner_kw)


def wrap_key(w) -> tuple:
    if w.kind == "device":
        return ("device", w.device_key_id)
    if w.kind == "member":
        return ("member", w.user_id)
    return ("recovery",)


def _refuse_logins_that_are_not_people(member_targets, what: str) -> None:
    """No copy of any vault's key, and no value sealed to one, is ever written for an
    agent's own login — an agent login holding a TEST vault key
    (`login_test_key`) included. `eligible_members` already leaves them out (they are
    never members); this refuses them by name, whatever eligibility says."""
    from .vault_members import not_a_person  # noqa: PLC0415 — vault_members imports zk

    ids = set()
    for t in member_targets:
        try:
            ids.add(int(str(t)))
        except ValueError:
            continue
    if ids and not_a_person(ids):
        raise _zk.ZkError(403, "not_a_person",
                          f"{what}: an agent's login is not a person, and holds "
                          "nothing in any vault")


def check_wrap_for(wrap: dict, recipient_jwk: dict, principal: str, what: str, *,
                   rsa_jwk: dict | None = None) -> dict:
    """A shape-checked wrap (`zk.check_key_wrap`) that may be WRITTEN to this recipient:
    its alg is one the recipient's key can receive (an RSA key takes rsa-oaep-4096, a
    P-256 key ecdh-es) and one `crypto_policy` allows for that kind of principal.

    `rsa_jwk`: the recipient's RSA key, when it has one a wrap may be made to (a machine's
    approved one, a person's). An rsa-oaep-4096 wrap is checked against it; and once it
    exists, an ecdh-es wrap is a DOWNGRADE (`refuse_downgrade`)."""
    wrap = _zk.check_key_wrap(wrap, what)
    if wrap["alg"] == crypto_registry.RSA_OAEP_4096 and rsa_jwk:
        recipient_jwk = rsa_jwk
    elif rsa_jwk:
        refuse_downgrade(wrap["alg"], what)
    if not crypto_registry.key_takes(wrap["alg"], recipient_jwk):
        raise _zk.ZkError(422, "zk_wrong_key_alg",
                          f"{what}: an {wrap['alg']} wrap cannot be made to this recipient's key")
    try:
        crypto_policy.require("kem", wrap["alg"], principal, what)
    except crypto_policy.AlgRefused as exc:
        raise _zk.ZkError(422, crypto_policy.AlgRefused.code, str(exc)) from None
    return wrap


def downgrade_refused() -> bool:
    """Is the downgrade guard on? `CRYPTO_REFUSE_DOWNGRADE` (default off): the canopy CLI —
    keepers, machines granting themselves — writes only ecdh-es until it writes RSA, so the
    guard is turned on with that CLI (docs/architecture/vault-crypto.md § Policy). The browser
    never downgrades (`writers.ts`), guard or not."""
    return bool(getattr(settings, "CRYPTO_REFUSE_DOWNGRADE", False))


def refuse_downgrade(alg: str, what: str) -> None:
    """Refuse a new P-256 (or hybrid) wrap or entry to a recipient that has an RSA key."""
    if alg != crypto_registry.RSA_OAEP_4096 and downgrade_refused():
        raise _zk.ZkError(422, "crypto_downgrade_refused",
                          f"{what}: this recipient has an RSA-4096 key; a new {alg} copy to it is refused")


def device_rsa(k) -> dict | None:
    return k.rsa_public_jwk if k.rsa_ready else None


def member_rsa(ks) -> dict | None:
    return ks.rsa_public_jwk if ks.rsa_kid else None


def parse_wraps(store: Store, kv: int, wraps: list, *, allow_recovery: bool) -> list:
    """Validate `[{kind, target, wrap}]` and return unsaved wrap rows."""
    _refuse_logins_that_are_not_people(
        [item.target for item in wraps if item.kind == "member"], "wraps")
    devices = {str(k.pk): k for k in store.eligible_devices()}
    members = {str(k.user_id): k for k in store.eligible_members()}
    out, seen = [], set()
    for i, item in enumerate(wraps):
        what = f"wraps[{i}]"
        kind, target, wrap = item.kind, item.target, item.wrap
        if kind == "device":
            try:
                key_id = str(uuid.UUID(str(target)))
            except ValueError as exc:
                raise _zk._shape(f"{what}: a device target is a device key id") from exc
            key = devices.get(key_id)
            if key is None:
                raise _zk.ZkError(422, "zk_invalid_target",
                              f"{what}: device key {key_id} is not an active device key with an ECDH "
                              f"key {store.device_scope}")
            row = store.wrap_model(**store.owner_kw, kv=kv, kind=kind, device_key=key,
                                   wrap=check_wrap_for(wrap, key.ecdh_public_jwk,
                                                       crypto_policy.device_principal(key), what,
                                                       rsa_jwk=device_rsa(key)))
        elif kind == "member":
            ks = members.get(str(target))
            if ks is None:
                raise _zk.ZkError(422, "zk_invalid_target",
                              f"{what}: user {target} is not a member of {store.member_scope} "
                              "with a vault key (Settings → Security)")
            made_for = getattr(item, "recipient_jkt", None)
            if made_for and made_for != ecdh_es.jkt(ks.public_jwk):
                raise _zk.ZkError(409, "zk_recipient_changed",
                              f"{ks.user.email} replaced their vault key meanwhile: check the new one with them and try again")
            row = store.wrap_model(**store.owner_kw, kv=kv, kind=kind, user=ks.user,
                                   wrap=check_wrap_for(wrap, ks.public_jwk, crypto_policy.PERSON, what,
                                                       rsa_jwk=member_rsa(ks)))
        elif kind == "recovery":
            if not allow_recovery:
                raise _zk.ZkError(422, "zk_invalid_target",
                              f"{what}: the recovery wrap is set only by enable or rotate")
            if target not in (None, ""):
                raise _zk._shape(f"{what}: a recovery wrap has no target")
            row = store.wrap_model(**store.owner_kw, kv=kv, kind=kind, wrap=_zk.check_recovery_wrap(wrap, what))
        else:
            raise _zk._shape(f"{what}: kind must be device, member or recovery")
        k = wrap_key(row)
        if k in seen:
            raise _zk._shape(f"{what}: a second wrap for the same target")
        if kind != "recovery":
            principal = crypto_policy.device_principal(row.device_key) if kind == "device" else crypto_policy.PERSON
            rotation_campaigns.check_floor(store, row.wrap["alg"], principal, what)
        seen.add(k)
        out.append(row)
    return out


def caller_can_open(rows: list, user) -> bool:
    """A member wrap to the caller's own keyset, or a device wrap to a key on a
    runner the caller OWNS (the canopy CLI acting as its device)."""
    return any((w.kind == "member" and w.user_id == user.pk)
               or (w.kind == "device" and w.device_key.runner.owner_id == user.pk) for w in rows)


def check_full_set(rows: list, user) -> None:
    """What a write that makes or replaces the key must carry: a way back if every
    passkey is lost (one recovery wrap, or a member wrap to someone whose own vault key
    has a recovery code), and a copy the writer can open."""
    recovery = [w for w in rows if w.kind == "recovery"]
    if len(recovery) > 1:
        raise _zk.ZkError(422, "zk_recovery_required", "at most one recovery wrap")
    if not recovery and not any(w.kind == "member" and _zk.has_recovery_seal(w.user_id) for w in rows):
        raise _zk.ZkError(422, "zk_recovery_required",
                      "include a recovery wrap, or a member wrap to someone whose vault key "
                      "has a recovery code")
    if not caller_can_open(rows, user):
        raise _zk.ZkError(422, "zk_caller_wrap_required",
                      "include a wrap you can open: a member wrap to your own vault key, or a device "
                      "wrap to a device key on a runner you own — else nobody you trust holds "
                      "the new vault key")


def parse_values(store: Store, values: list, *, allow_sealed: bool = False) -> dict[str, str]:
    """`allow_sealed`: a `zks1:` value is accepted too — only where the store takes
    them, and never by enable/rotate, which must leave every value `zk1`."""
    from .zk_seal import (  # cycle: agents.zk_seal -> agents.zk  # noqa: PLC0415
        check_sealed_value, is_sealed, sealed_targets)

    sealed_ok = allow_sealed and store.accepts_sealed
    # A credential a person delegated is sealed to the machines that run the agent and
    # never written here: under the vault key, every member could read it (`accounts`).
    delegated = set(store.secrets().filter(account="delegated").values_list("name", flat=True))
    out: dict[str, str] = {}
    for i, v in enumerate(values):
        name = (v.name or "").strip()
        if not name:
            raise _zk._shape(f"values[{i}]: name is required")
        if name in out:
            raise _zk._shape(f"values[{i}]: {name} appears twice")
        if name in delegated:
            raise _zk.ZkError(409, "delegated_entry",
                              f"values[{i}]: {name} is a credential a person delegated to {store.label}; "
                              "only they can replace it, and it is never under the vault key")
        if sealed_ok and is_sealed(v.value_zk):
            out[name] = check_sealed_value(v.value_zk, name)
            _refuse_logins_that_are_not_people(
                [t for kind, t in sealed_targets(out[name]) if kind == "member"], f"values[{i}]")
        else:
            out[name] = _zk.check_value_zk(v.value_zk, name)
    return out


def require_coverage(store: Store, names) -> None:
    """Every stored value must be in the body: one left behind would be under a
    retired key (rotate), or sealed to readers the new key replaces (an agent's enable)."""
    # Not a delegated entry: it is sealed to machines, never under the vault key.
    missing = sorted(set(store.secrets().exclude(account="delegated").values_list("name", flat=True))
                     - set(names))
    if missing:
        raise _zk.ZkError(422, "zk_values_incomplete",
                      "every stored credential must be included; missing: " + ", ".join(missing))


def value_digest(value_zk: str) -> str:
    """What a compare-and-swap `expect` names: hex SHA-256 of the stored text."""
    return hashlib.sha256(value_zk.encode()).hexdigest() if value_zk else ""


def check_expected(store: Store, values: list) -> None:
    """Compare-and-swap for a values write: every value carrying `expect` must still
    be what the caller read, under the vault's row lock."""
    want = {(v.name or "").strip(): v.expect for v in values if getattr(v, "expect", None) is not None}
    if not want:
        return
    have = dict(store.secrets().filter(name__in=list(want)).values_list("name", "value_zk"))
    changed = sorted(n for n, e in want.items() if value_digest(have.get(n, "")) != e.strip().lower())
    if changed:
        raise _zk.ZkError(409, "zk_value_changed",
                      "changed since you read it (re-read and try again): " + ", ".join(changed))


def _by(user):
    return user if getattr(user, "is_authenticated", False) else None


def write_values(store: Store, values: dict[str, str], kv: int, user, *, rotating: bool = False,
                 set_at: dict | None = None) -> None:
    """Upsert each value. Where the model records when a value was really set
    (`VaultSecret.value_set_at`): now, or `set_at[name]` for a copy of another vault's
    value; a rotation (`rotating`) re-seals the same values and keeps it."""
    defaults = {"kv": kv, "updated_by": _by(user)}
    tracks = any(f.name == "value_set_at" for f in store.secret_model._meta.get_fields())
    now = timezone.now()
    for name, value_zk in values.items():
        extra = {"value_set_at": (set_at or {}).get(name) or now} if tracks and not rotating else {}
        store.secret_model.objects.update_or_create(**store.owner_kw, name=name,
                                                    defaults={**defaults, **extra, "value_zk": value_zk})


def save_wraps(rows: list, user, store: Store) -> None:
    for w in rows:
        w.created_by = _by(user)
    store.wrap_model.objects.bulk_create(rows)
    ids = [w.device_key_id for w in rows if w.kind == "device"]
    if ids:
        scope = _fleet_scope(store)
        transaction.on_commit(lambda: _share_with_fleets(ids, scope))


def _fleet_scope(store: Store) -> tuple[str, Any]:
    """The one vault a grant wrote to, as `fleets.share_device_wraps` narrows to it."""
    if "agent" in store.owner_kw:
        return ("agent", store.owner_kw["agent"].pk)
    return ("vault", store.owner_kw["vault"].pk)


def _share_with_fleets(device_key_ids: list, scope: tuple[str, Any]) -> None:
    """A copy made for one machine of a runner fleet reaches every machine of its tree
    (`fleets.share_device_wraps`): they all hold the one ECDH key the copy is wrapped to.
    Run once the grant has committed, outside the vault's row lock, and for that one vault
    only, so a grant costs the same whatever else the fleet holds. Best effort: the grant
    stands either way, and the scaler's tick hands the copies on if this did not."""
    from apps.harness import fleets  # noqa: PLC0415 — harness imports the vault modules

    try:
        with transaction.atomic():
            fleets.share_device_wraps(device_key_ids, only=scope)
    except Exception:  # noqa: BLE001 — never turn a grant into an error
        logger.exception("sharing a fleet member's vault copy failed")


#: How long a write waits for another write of the same vault to finish before it is
#: refused as busy (`lock_row`), instead of waiting as long as the other one takes.
LOCK_WAIT = "5s"


def lock_row(model, pk):
    """`model` row `pk`, locked for this transaction. On PostgreSQL the wait is bounded by
    `LOCK_WAIT`: a vault another write holds answers 409 `zk_vault_busy` (retry), so a
    browser is never left waiting on a lock."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'")
    try:
        return model.objects.select_for_update().get(pk=pk)
    except OperationalError as exc:
        cause = exc.__cause__
        if getattr(cause, "sqlstate", None) == "55P03" or getattr(cause, "pgcode", None) == "55P03":
            raise _zk.ZkError(409, "zk_vault_busy",
                              "another change to this vault is in progress; retry in a moment") from exc
        raise


def _require_kv(store: Store, kv: int) -> None:
    if kv != store.kv:
        raise _zk.ZkError(409, "zk_kv_mismatch", f"the vault key is at kv {store.kv}, not {kv}")


# ---- the writes ---------------------------------------------------------------------

def enable(store: Store, *, kv: int, wraps: list, values: list, user, already: str) -> Store:
    """Make the vault's first key (kv 1), atomically: its copies, every value as
    ciphertext. `already` is the refusal when it has a key. Returns the locked store,
    for the caller to finish its own flags inside the same transaction."""
    if kv != 1:
        raise _zk.ZkError(422, "zk_kv_mismatch", "enable starts the vault key at kv 1")
    store = store.lock()
    if store.kv != 0:
        raise _zk.ZkError(409, "zk_already_enabled", already)
    rows = parse_wraps(store, kv, wraps, allow_recovery=True)
    check_full_set(rows, user)
    vals = parse_values(store, values)
    require_coverage(store, vals)
    store.wraps().delete()
    save_wraps(rows, user, store)
    write_values(store, vals, kv, user)
    store.save_kv(kv)
    return store


def set_values(store: Store, *, kv: int, values: list, user, set_at: dict | None = None,
               take_sealed: bool = False) -> list[str]:
    """Upsert ciphertext values at the current kv (non-clobbering). `set_at`: see
    `write_values`.

    Once the vault has a key, a value enters it as `zk1` under that key (docs/architecture/vault.md
    § How a value enters a vault). A value sealed to its readers is taken then only when the
    caller passes `sealed` (a secret request answered by someone with no copy of the key); before
    the vault has a key (kv 0) sealing is the only way in, and making the key re-encrypts them."""
    from .zk_seal import is_sealed  # cycle: zk_seal -> zk  # noqa: PLC0415

    with transaction.atomic():
        store = store.lock()
        if store.kv == 0 and not store.accepts_sealed:
            raise _zk.ZkError(409, "zk_no_vault_key", f"{store.label} has no vault key yet")
        _require_kv(store, kv)
        rotation_campaigns.refuse_writes(store, "a new value")
        if store.kv > 0 and not take_sealed and any(is_sealed(getattr(v, "value_zk", "")) for v in values):
            raise _zk.ZkError(409, "zk_vault_key_required",
                              f"{store.label} has a vault key: write each value under it (zk1). A value "
                              "sealed to its readers would stay unreadable to every machine approved later")
        vals = parse_values(store, values, allow_sealed=store.kv == 0 or take_sealed)
        if store.kv == 0 and any(not v.startswith(("zks1:", "zks2:", "zks3:")) for v in vals.values()):
            raise _zk.ZkError(409, "zk_no_vault_key",
                          f"{store.label} has no vault key yet: seal values to its recipients (zks1), "
                          "or create the vault key first")
        _require_readable_seals(store, vals)
        check_expected(store, values)
        write_values(store, vals, kv, user, set_at=set_at)
    return sorted(vals)


def _require_readable_seals(store: Store, vals: dict[str, str]) -> None:
    """A `zks1` value is sealed by whoever writes it, so the server checks what the writer
    cannot be trusted to: it names the vault's current key version, and every recipient is
    someone who may read this vault now. Without this a non-admin who answers a secret request
    could store a value only keys of their choosing can open, and the secret would show as set
    while nobody the vault trusts could use it."""
    from .zk_seal import is_sealed, sealed_entries, sealed_kv, sealed_targets  # cycle: zk_seal -> zk  # noqa: PLC0415

    sealed = {n: v for n, v in vals.items() if is_sealed(v)}
    if not sealed:
        return
    devices, members = store.eligible_devices(), store.eligible_members()
    allowed = (set().union(*(_zk.device_targets(k) for k in devices))
               | {("member", str(ks.user_id)) for ks in members})
    by_name = {t: k for k in devices for _, t in _zk.device_targets(k)}
    for name, value in sealed.items():
        refuse_downgraded_seal(name, value, devices, members)
        for kind, target, alg in sealed_entries(value):
            k = by_name.get(target) if kind == "device" else None
            if kind == "member" or k is not None:
                rotation_campaigns.check_floor(store, alg, crypto_policy.device_principal(k) if k is not None
                                               else crypto_policy.PERSON, f"{name}: {kind} {target}")
        if sealed_kv(value) != store.kv:
            raise _zk.ZkError(422, "zk_kv_mismatch",
                              f"{name}: sealed at key version {sealed_kv(value)}, but {store.label} is at "
                              f"{store.kv} — reload and try again")
        stranger = sealed_targets(value) - allowed
        if stranger:
            raise _zk.ZkError(422, "zk_unknown_recipient",
                              f"{name}: sealed to someone who may not read {store.label} (or who was removed "
                              "since the page loaded) — reload and try again")


def refuse_downgraded_seal(name: str, value: str, devices, members) -> None:
    """With the downgrade guard on: a sealed value must not reach a recipient that has an RSA
    key through P-256. A zks3 entry to it must be RSA. A zks1 value (P-256 for everyone) to
    one is allowed only while a machine among its readers runs a CLI that cannot read zks3
    (`canopy_release.reads_vault_v3`): the one case the writer cannot do better."""
    from apps.harness import canopy_release  # noqa: PLC0415 — harness imports agents
    from .zk_seal import SEALED_V3_PREFIX, sealed_entries  # cycle: zk_seal -> zk  # noqa: PLC0415

    if not downgrade_refused():
        return
    rsa_names = ({("device", k.ecdh_jkt) for k in devices if k.rsa_ready}
                 | {("member", str(ks.user_id)) for ks in members if ks.rsa_kid})
    entries = sealed_entries(value)
    to_rsa_holders = [(kind, target, alg) for kind, target, alg in entries if (kind, target) in rsa_names]
    if not to_rsa_holders:
        return
    if value.startswith(SEALED_V3_PREFIX):
        refuse_downgrade(to_rsa_holders[0][2], f"{name}: {to_rsa_holders[0][0]} {to_rsa_holders[0][1]}")
        return
    readers = {k.ecdh_jkt: k for k in devices}
    if all(canopy_release.reads_vault_v3(readers[t].runner.health) for kind, t, _ in entries
           if kind == "device" and t in readers):
        refuse_downgrade(to_rsa_holders[0][2], f"{name}: {to_rsa_holders[0][0]} {to_rsa_holders[0][1]}")


def add_wraps(store: Store, *, kv: int, wraps: list, user, only_new: bool = False) -> int:
    """Grant: add (or replace) device/member wraps at the current kv. `only_new` (a
    keeper) refuses a target that already holds a copy, checked under the vault's row
    lock so two keepers racing make exactly one grant."""
    with transaction.atomic():
        store = store.lock()
        _require_kv(store, kv)
        if kv == 0:
            raise _zk.ZkError(409, "zk_no_vault_key", f"{store.label} has no vault key yet to grant")
        rotation_campaigns.refuse_writes(store, "a new copy of the key")
        rows = parse_wraps(store, kv, wraps, allow_recovery=False)
        for w in rows:
            held = store.wraps().filter(kv=kv, kind=w.kind, device_key=w.device_key, user=w.user)
            if only_new and held.exists():
                raise _zk.ZkError(409, "zk_not_pending",
                              f"{w.kind} {w.device_key_id or w.user_id} already holds a copy — a keeper "
                              "only adds copies, never replaces one")
            held.delete()
        save_wraps(rows, user, store)
    return len(rows)


def rotate(store: Store, *, new_kv: int, wraps: list, values: list, user, keeper: bool = False,
           executed_by: str = "") -> None:
    """A fresh vault key: replace every wrap and every value atomically. Every target
    that holds a wrap now and still qualifies must get one at new_kv — so a person or
    machine removed since is left out, and the copy they kept opens nothing new.

    `keeper`: a keeper's rotation (`vault_keeper.rotate`) wraps only to holders it can
    vouch for itself; whoever it leaves out shows as pending and is let in again the
    usual way, so it is not refused for leaving someone out. It cannot make a recovery
    code, so it needs only a copy for the person it works for; the vault's own recovery
    code (if it had one) opens nothing new until a person rotates once from a browser.

    While a rotation campaign is due on the vault (`rotation_campaigns.vault_plan`), every
    new copy must be one its target policy allows, and a required rotation may leave out
    exactly the holders with no allowed key, who are recorded as dropped. Two clients
    racing both name `kv + 1` under the row lock: one wins, the other gets 409."""
    with transaction.atomic():
        store = store.lock()
        if store.kv == 0:
            raise _zk.ZkError(409, "zk_no_vault_key", f"{store.label} has no vault key yet: create it (enable)")
        if new_kv != store.kv + 1:
            raise _zk.ZkError(409, "zk_kv_mismatch",
                          f"the vault key is at kv {store.kv}; rotate to kv {store.kv + 1}")
        plan = rotation_campaigns.vault_plan(store)
        rows = parse_wraps(store, new_kv, wraps, allow_recovery=True)
        if plan is not None:
            plan.check(rows)
        if keeper:
            # A keeper cannot make a new recovery code (a person must see it); it must leave
            # a person's copy, so the vault still opens with a passkey.
            if not any(w.kind == "member" for w in rows) or not caller_can_open(rows, user):
                raise _zk.ZkError(422, "zk_caller_wrap_required",
                                  "a keeper's new key must go to the person the keeper works for")
        else:
            check_full_set(rows, user)
        given = {wrap_key(w) for w in rows}
        eligible = ({("device", k.pk) for k in store.eligible_devices()}
                    | {("member", k.user_id) for k in store.eligible_members()})
        current = {wrap_key(w) for w in store.wraps().filter(kv=store.kv) if w.kind != "recovery"}
        left_out = {(k[0], str(k[1])) for k in (current & eligible) - given}
        droppable = set(plan.droppable) if plan is not None else set()
        missing = sorted(t for _, t in left_out - droppable)
        if missing and not keeper:
            raise _zk.ZkError(422, "zk_rewrap_required",
                          "re-wrap for every remaining target; missing: " + ", ".join(missing))
        vals = parse_values(store, values)
        require_coverage(store, vals)
        store.wraps().delete()
        save_wraps(rows, user, store)
        write_values(store, vals, new_kv, user, rotating=True)
        store.save_kv(new_kv)
        if plan is not None:
            rotation_campaigns.finish_vault(plan, store, new_kv=new_kv, missing=left_out,
                                            executed_by=executed_by or getattr(user, "email", "") or "")


# ---- the read a member's client grants and rotates from ----------------------------------

def device_target(k, kem: dict | None = None) -> dict:
    """`kem`: the vault's lists (`rotation_campaigns.kem_lists`); default the policy in force."""
    from apps.harness import canopy_release, machine_names  # noqa: PLC0415 — harness imports agents

    fleet = k.runner.fleet if k.runner.fleet_id else None
    algs = (kem or crypto_policy.policy()["kem"])[crypto_policy.device_principal(k)]
    return {"kind": "device", "target": str(k.pk), "runner": str(k.runner_id),
            "runner_name": k.runner.name, "label": k.label, "device_kind": k.kind,
            "ecdh_jkt": k.ecdh_jkt, "public_jwk": k.ecdh_public_jwk, "ecdh_public_jwk": k.ecdh_public_jwk,
            # A fleet's machines are let in together, on the fleet's page.
            "fleet_id": str(fleet.pk) if fleet else "", "fleet_name": machine_names.fleet_name(k.runner),
            "fleet_workspace": fleet.workspace_id if fleet else "", **rsa_of_device(k),
            # What a writer may make for it, preferred first, and whether its CLI reads zk-v3.
            "kem_algs": algs, "blocked": blocked_reason(algs, k.rsa_ready),
            "reads_v3": canopy_release.reads_vault_v3(k.runner.health)}


def rsa_of_device(k) -> dict:
    """A machine's APPROVED RSA key, for a client to wrap to and endorse (vault-crypto.md
    § A machine's keys); {} when it has none approved."""
    return {"rsa_public_jwk": k.rsa_public_jwk, "rsa_kid": k.rsa_kid} if k.rsa_ready else {}


def person_kem_algs() -> list[str]:
    return list(crypto_policy.policy()["kem"][crypto_policy.PERSON])


def rsa_of_member(ks) -> dict:
    """A person's RSA key and their P-256 key's binding of it (§ A person's keys); {} when none."""
    if ks is None or not ks.rsa_kid:
        return {}
    return {"rsa_public_jwk": ks.rsa_public_jwk, "rsa_kid": ks.rsa_kid, "rsa_binding": ks.rsa_binding}


def blocked_reason(algs: list[str], has_rsa: bool) -> str:
    """Why no copy can be written to a holder now ("" when one can): the algs a writer may use
    for it leave out every key it has (a vault's floor or a due campaign: RSA only)."""
    if rotation_campaigns.usable_alg(list(algs), has_rsa):
        return ""
    return (f"no key of an allowed algorithm ({', '.join(algs) or 'none'}): "
            + ("it needs an RSA-4096 key" if not has_rsa else "its RSA key is not allowed"))


def member_target(ks, role_of=None, kem: dict | None = None) -> dict:
    algs = (kem or crypto_policy.policy()["kem"])[crypto_policy.PERSON]
    out = {"kind": "member", "target": str(ks.user_id), "email": ks.user.email,
           "public_jwk": ks.public_jwk, **rsa_of_member(ks), "kem_algs": list(algs),
           "blocked": blocked_reason(algs, bool(ks.rsa_kid))}
    if role_of is not None:
        out["role"] = role_of(ks.user_id) or ""
    return out


def pending_targets(store: Store, *, has_key: bool, current: list | None = None) -> list[dict]:
    """Eligible principals with no wrap at the current kv: who should be granted to
    next. Before the key exists, every eligible principal (what enable wraps to).
    `current`: the store's wraps at its current kv, when the caller read them already."""
    if current is None and has_key:
        current = list(store.wraps().filter(kv=store.kv))
    have = {wrap_key(w) for w in current} if has_key else set()
    kem = rotation_campaigns.kem_lists(store)
    out = [device_target(k, kem) for k in store.eligible_devices() if ("device", k.pk) not in have]
    out += [member_target(ks, store.role_of, kem) for ks in store.eligible_members()
            if ("member", ks.user_id) not in have]
    return out


def wrap_rows(store: Store) -> list[dict]:
    """Every wrap, public data, each saying whether its holder still qualifies."""
    from apps.harness import canopy_release  # noqa: PLC0415 — harness imports agents

    devices = {k.pk for k in store.eligible_devices()}
    members = {ks.user_id: ks for ks in store.eligible_members()}
    kem = rotation_campaigns.kem_lists(store)
    out = []
    for w in (store.wraps().select_related("device_key__runner", "user", "created_by")
              .order_by("kv", "kind", "id")):
        row = {"kind": w.kind, "kv": w.kv, "wrap": w.wrap, "created_at": w.created_at,
               "created_by_email": w.created_by.email if w.created_by_id else "",
               "target": None, "label": "", "current": True}
        if w.kind == "device":
            k = w.device_key
            row.update(target=str(k.pk), label=f"{k.runner.name} · {k.label or k.kind}",
                       ecdh_jkt=k.ecdh_jkt, current=k.pk in devices, public_jwk=k.ecdh_public_jwk or None,
                       ecdh_public_jwk=k.ecdh_public_jwk or None, **rsa_of_device(k),
                       kem_algs=kem[crypto_policy.device_principal(k)],
                       blocked=blocked_reason(kem[crypto_policy.device_principal(k)], k.rsa_ready),
                       reads_v3=canopy_release.reads_vault_v3(k.runner.health))
        elif w.kind == "member":
            ks = members.get(w.user_id)
            row.update(target=str(w.user_id), label=w.user.email, current=ks is not None,
                       public_jwk=ks.public_jwk if ks is not None else None, **rsa_of_member(ks),
                       kem_algs=kem[crypto_policy.PERSON],
                       blocked=blocked_reason(kem[crypto_policy.PERSON], bool(ks is not None and ks.rsa_kid)))
        out.append(row)
    return out


def rotation_recommended(wraps: list[dict]) -> bool:
    """A wrap whose holder no longer qualifies (key revoked, member removed) still opens
    the key it was made for: only a rotation retires it."""
    return any(not w["current"] for w in wraps if w["kind"] != "recovery")
